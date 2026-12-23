"""M115/S07: bay init, plan, approve, up, show and rollback.

Every test builds a throwaway fleet repo and app repo under tmp_path, with a
fake deploy and a fake box (it serves the receipt the fake deploy left). No
network, no SSH, no Ansible. The one live test, test_live_plan_up_roundtrip,
skips unless BAY_LIVE_E2E=1.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import yaml
from typer.testing import CliRunner

from bay_cli import apply as applymod
from bay_cli import git as git_mod
from bay_cli import lockfile, paths
from bay_cli import plan as planmod
from bay_cli.cli import app
from bay_cli.context import Context
from bay_cli.fleet import GENERATED_SERVICES

ROOT = Path(__file__).resolve().parent.parent
PLAN_SCHEMA = json.loads((ROOT / "src/bay_cli/schemas/plan.schema.json").read_text())
SENTINEL = "sentinel_value_that_must_never_be_printed"

BANNED = re.compile(
    r"\b(accessor(y|ies)|rigs?|regions?|placements?|group_vars|inventor(y|ies)|playbooks?"
    r"|roles?|reconcilers?|consumers?|snapshots?|vaults?|stacks?|hosts?)\b",
    re.IGNORECASE,
)

FLEET_TOML = """\
name = "testfleet"
default_box = "box-1"
default_domain = "example.com"
primary_env = "production"

[boxes.box-1]
env = "production"

[resources.postgres]
kind = "postgres"
box = "box-1"
image = "postgres:16"
port = 5432

[tailnet]
allowlist = ["100.64.0.0/10"]
"""

APP_TOML = """\
name = "webapp"
fleet = "testfleet"
image = "ghcr.io/acme/webapp:1"
port = 3000
secrets = ["SESSION_SECRET"]
needs = ["postgres"]

[env]
LOG_LEVEL = "info"

[access]
mode = "public"

[[mounts]]
path = "/data"
volume = "data"
backup = false

[deploy.production]
domain = "webapp.example.com"
"""

runner = CliRunner()


# ── fixtures ────────────────────────────────────────────────────────────────


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def commit_all(repo: Path, message: str) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture(autouse=True)
def _git_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "gitconfig"
    cfg.write_text(
        "[user]\n\tname = Test\n\temail = test@example.com\n"
        "[init]\n\tdefaultBranch = main\n[commit]\n\tgpgsign = false\n"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for var in ("BAY_FLEET", "BAY_FLEET_NAME"):
        monkeypatch.delenv(var, raising=False)


#: The inventory host of each fake box. As on a real fleet, it is an address, not
#: the box name: a receipt's ``box`` is the ``inventory_hostname``.
FAKE_HOSTS = {"box-1": "192.0.2.11", "box-2": "192.0.2.12"}

#: The fake inventory (``hosts/production``): box-1 is group ``one``, box-2 is ``two``.
FAKE_INVENTORY = (
    "[production:children]\none\ntwo\n\n"
    f"[one]\n{FAKE_HOSTS['box-1']}\n\n[two]\n{FAKE_HOSTS['box-2']}\n"
)


def fake_host(box: str) -> str:
    return FAKE_HOSTS.get(box, f"host-of-{box}")


class FakeBox:
    """Holds one receipt per box env. A deploy writes it from the fleet's services file.

    Every box of the env (bay.fleet.toml ``[boxes]``) reads that receipt with its
    own ``box``: the inventory host of the box (:func:`fake_host`), not its name.
    ``fail_boxes`` makes those boxes report ``failed`` (the deploy raises),
    ``unreached`` keeps the receipt those boxes had before the deploy
    (Ansible stopped before them).
    """

    def __init__(self) -> None:
        self.receipts: dict[str, dict[str, Any]] = {}
        self.deploys: list[str] = []
        self.fail = False
        self.fail_boxes: set[str] = set()
        self.unreached: set[str] = set()
        #: ``(box env, box) -> receipt`` where a box differs from the env's receipt.
        self.per_box: dict[tuple[str, str], dict[str, Any] | None] = {}
        #: Per deploy: the config files the deploy would copy, relative path -> bytes.
        self.config_files: list[dict[str, bytes] | None] = []
        #: Per deploy: the ``limit`` it got (None: the whole box env).
        self.limits: list[dict[str, Any] | None] = []
        #: Per receipt read: the ``hosts`` it asked (None: every host).
        self.reads: list[list[str] | None] = []
        #: Per deploy: the ``tags`` and the ``first_images`` it got (None: not passed).
        self.tags: list[str | None] = []
        self.first_images: list[dict[str, Any] | None] = []

    def deploy(
        self,
        cx: Context,
        box_env: str,
        *,
        config_files_root: Path | None = None,
        limit: dict[str, Any] | None = None,
        tags: str | None = None,
        first_images: dict[str, Any] | None = None,
        code_targets: Any = None,
    ) -> None:
        """``limit`` (a scoped bay up): only the boxes on those hosts get a new receipt.

        ``tags`` and ``first_images`` (2.27.0) are recorded per deploy.
        """
        from bay_cli import gitrepo

        self.deploys.append(box_env)
        self.tags.append(tags)
        self.first_images.append(None if first_images is None else dict(first_images))
        self.limits.append(None if limit is None else dict(limit))
        skipped = (
            set()
            if limit is None
            else {b for b in self._boxes(cx, box_env) if fake_host(b) not in limit["hosts"]}
        )
        unreached = self.unreached | skipped
        self.config_files.append(
            None
            if config_files_root is None
            else {
                p.relative_to(config_files_root).as_posix(): p.read_bytes()
                for p in sorted(config_files_root.rglob("*"))
                if p.is_file()
            }
        )
        data = yaml.safe_load((cx.fleet_root / GENERATED_SERVICES).read_text().split("\n", 1)[1])
        entries = {**(data.get("accessories") or {}), **(data.get("services") or {})}
        previous = self.receipts.get(box_env)
        for b in self._boxes(cx, box_env):
            if b in unreached and (box_env, b) not in self.per_box:
                self.per_box[(box_env, b)] = (
                    None
                    if previous is None
                    else {**copy.deepcopy(previous), "box": fake_host(b)}
                )
            elif b not in unreached:
                self.per_box.pop((box_env, b), None)
        before = {
            c["name"]: c for c in (self.receipts.get(box_env) or {}).get("containers", [])
        }

        def row(name: str, entry: dict[str, Any]) -> dict[str, Any]:
            digest = hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()[:16]
            old = before.get(name)
            action = (
                "create"
                if old is None
                else "noop"
                if (old["config_hash"], old["image"]) == (digest, entry.get("image"))
                else "recreate"
            )
            return {
                "name": name,
                "image": entry.get("image"),
                "config_hash": digest,
                "action": action,
                "healthy": True,
            }

        self.receipts[box_env] = {
            "receipt_version": 1,
            "env": box_env,
            "box": fake_host("box-1"),
            "deployed_at": "2026-10-06T12:00:00Z",
            # What the real deploy records: version.yml and the framework HEAD.
            "framework_version": paths.read_installed_version(cx.framework_root),
            "framework_commit": git_mod.head_commit(cx.framework_root),
            "fleet_commit": gitrepo.head(cx.fleet_root),
            "result": "failed" if self.fail else "ok",
            "containers": [row(name, entry) for name, entry in sorted(entries.items())],
            "projects": {},
        }
        for b in self.fail_boxes:
            self.per_box[(box_env, b)] = {
                **self.receipts[box_env],
                "box": fake_host(b),
                "result": "failed",
            }
        if self.fail or self.fail_boxes:
            from bay_cli.errors import BayError

            raise BayError("the deploy failed on the box")

    def container(self, name: str, env: str = "production") -> dict[str, Any]:
        return next(c for c in self.receipts[env]["containers"] if c["name"] == name)

    @staticmethod
    def _boxes(cx: Context, box_env: str) -> list[str]:
        try:
            doc = tomllib.loads((cx.fleet_root / "bay.fleet.toml").read_text())
        except (OSError, tomllib.TOMLDecodeError):
            return ["box-1"]
        found = sorted(
            name for name, b in (doc.get("boxes") or {}).items() if b.get("env") == box_env
        )
        return found or ["box-1"]

    def read(
        self, cx: Context, box_env: str, *, hosts: list[str] | None = None
    ) -> list[dict[str, Any]]:
        self.reads.append(None if hosts is None else list(hosts))
        out = []
        for b in self._boxes(cx, box_env):
            if hosts is not None and fake_host(b) not in hosts:
                continue
            if (box_env, b) in self.per_box:
                receipt = self.per_box[(box_env, b)]
            else:
                template = self.receipts.get(box_env)
                receipt = None if template is None else {**template, "box": fake_host(b)}
            out.append({"env": box_env, "box": fake_host(b), "receipt": receipt, "error": None})
        return out


@pytest.fixture
def box(monkeypatch: pytest.MonkeyPatch) -> FakeBox:
    fake = FakeBox()
    monkeypatch.setattr(planmod, "default_receipt_reader", fake.read)
    monkeypatch.setattr(applymod, "default_deploy", fake.deploy)
    return fake


@pytest.fixture
def world(tmp_path: Path, box: FakeBox) -> dict[str, Path]:
    fleet = tmp_path / "fleet"
    (fleet / "group_vars" / "all").mkdir(parents=True)
    (fleet / "group_vars" / "production").mkdir(parents=True)
    (fleet / "hosts").mkdir()
    (fleet / "projects").mkdir()
    (fleet / "bay.fleet.toml").write_text(FLEET_TOML)
    (fleet / "group_vars" / "all" / "main.yml").write_text("---\nstack_name: testfleet\n")
    (fleet / "group_vars" / "production" / "secrets.yml").write_text(
        yaml.safe_dump(
            {"secrets": {"WEBAPP_SESSION_SECRET": SENTINEL, "WEBAPP_POSTGRES_PASSWORD": SENTINEL}}
        )
    )
    (fleet / "hosts" / "production").write_text(FAKE_INVENTORY)
    (fleet / "projects" / ".gitkeep").write_text("")
    git(fleet, "init", "-q")
    commit_all(fleet, "fleet")
    # A 2.1 fleet: format = 2 (a writer verb sets it; readers never do).
    from bay_cli import layout

    layout.ensure(fleet)
    # The fleet was compiled before (as after `bay import`): the shared postgres runs.
    with planmod.compiled_fleet(Context.for_fleet_root(fleet)) as comp:
        assert comp.result is not None, comp.errors
        (fleet / GENERATED_SERVICES).write_text(comp.result.text())
    commit_all(fleet, "compile")

    # The app's remote is a bare repo; the app checkout is a clone of it. The
    # lock names the remote (repo), never the checkout.
    remote = tmp_path / "remotes" / "webapp.git"
    remote.parent.mkdir()
    git(tmp_path, "init", "-q", "--bare", str(remote))
    app_repo = tmp_path / "webapp"
    git(tmp_path, "clone", "-q", str(remote), str(app_repo))
    (app_repo / "bay.toml").write_text(APP_TOML)
    commit_all(app_repo, "app")
    git(app_repo, "push", "-q", "-u", "origin", "main")
    lockfile.write(
        lockfile.lock_path(fleet, "webapp"),
        lockfile.new_lock("webapp", repo=str(remote)),
    )
    commit_all(fleet, "bay: init webapp")
    return {"fleet": fleet, "app": app_repo, "remote": remote}


def cx_of(world: dict[str, Path]) -> Context:
    return Context.for_fleet_root(world["fleet"])


def project(world: dict[str, Path], *, cwd: Path | None = None) -> planmod.ProjectRef:
    """The webapp project as a command run inside its checkout sees it."""
    return planmod.load_project(cx_of(world), "webapp", cwd=cwd or world["app"])


def make(world: dict[str, Path], **kw: Any) -> dict[str, Any]:
    return planmod.make_plan(project(world), planmod.PlanOptions(**kw))


def do_up(world: dict[str, Path], **kw: Any) -> dict[str, Any]:
    force = kw.pop("force", False)
    reason = kw.pop("reason", None)
    plan_id = kw.pop("plan_id", None)
    flags = {k: kw.pop(k) for k in ("allow_dirty", "take_over") if k in kw}
    return applymod.up(
        project(world),
        planmod.PlanOptions(**kw),
        force=force,
        reason=reason,
        plan_id=plan_id,
        **flags,
    )


def edit_app(
    world: dict[str, Path], old: str, new: str, *, commit: bool = True, push: bool = True
) -> str:
    path = world["app"] / "bay.toml"
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new, 1))
    if not commit:
        return ""
    sha = commit_all(world["app"], f"edit {new[:20]}")
    if push:
        git(world["app"], "push", "-q", "origin", "main")
    return sha


def cli(world: dict[str, Path], *args: str, cwd: Path | None = None) -> Any:
    old = Path.cwd()
    os.chdir(cwd or world["app"])
    try:
        return runner.invoke(app, ["--fleet", str(world["fleet"]), *args])
    finally:
        os.chdir(old)


def lock_of(world: dict[str, Path]) -> dict[str, Any]:
    raw = lockfile.read(lockfile.lock_path(world["fleet"], "webapp"))
    assert raw is not None
    return raw


# ── verdicts and exit codes ─────────────────────────────────────────────────


def test_plan_verdict_exit_codes(world: dict[str, Path], box: FakeBox) -> None:
    # auto: a first plan only creates
    result = cli(world, "plan", "--json")
    plan = json.loads(result.stdout)
    assert (plan["verdict"], result.exit_code) == ("auto", 0)
    assert {s["action"] for s in plan["steps"]} == {"create"}

    do_up(world)

    # approve: a destructive step (the volume is renamed)
    edit_app(world, 'volume = "data"', 'volume = "files"')
    result = cli(world, "plan", "--json")
    plan = json.loads(result.stdout)
    assert (plan["verdict"], result.exit_code) == ("approve", 10)

    # blocked: a needed secret is missing
    edit_app(world, 'secrets = ["SESSION_SECRET"]', 'secrets = ["SESSION_SECRET", "API_KEY"]')
    result = cli(world, "plan", "--json")
    plan = json.loads(result.stdout)
    assert (plan["verdict"], result.exit_code) == ("blocked", 20)
    assert any("WEBAPP_API_KEY" in b for b in plan["blockers"])

    # stale: the pin moves after a plan was saved
    edit_app(world, 'secrets = ["SESSION_SECRET", "API_KEY"]', 'secrets = ["SESSION_SECRET"]')
    edit_app(world, 'volume = "files"', 'volume = "data"')
    saved = json.loads(cli(world, "plan", "--json").stdout)
    raw = lock_of(world)
    raw["envs"]["production"]["deployed_at"] = "2026-10-07T00:00:00Z"
    lockfile.write(lockfile.lock_path(world["fleet"], "webapp"), raw)
    commit_all(world["fleet"], "the pin moves")  # a dirty fleet would block first
    result = cli(world, "plan", "--json", "--plan-id", saved["plan_id"])
    plan = json.loads(result.stdout)
    assert (plan["verdict"], result.exit_code) == ("stale", 30)
    assert plan["stale"] and "pin moved" in plan["stale"][0]


def test_destructive_step_requires_approve(world: dict[str, Path], box: FakeBox) -> None:
    do_up(world)
    edit_app(world, 'volume = "data"', 'volume = "files"')

    refused = cli(world, "up", "--json")
    assert refused.exit_code == 10
    plan = json.loads(refused.stdout)
    assert plan["verdict"] == "approve"
    deploys_before = len(box.deploys)

    assert cli(world, "approve", plan["plan_id"]).exit_code != 0  # no reason, no approval
    ok = cli(world, "approve", plan["plan_id"], "--reason", "the old volume holds test data")
    assert ok.exit_code == 0, ok.output
    approved = json.loads(cli(world, "plan", "--json").stdout)
    assert approved["plan_id"] == plan["plan_id"]
    assert approved["verdict"] == "auto" and approved["approval"]["reason"]

    done = cli(world, "up", "--json")
    assert done.exit_code == 0, done.output
    assert len(box.deploys) == deploys_before + 1
    msgs = git(world["fleet"], "log", "--format=%s", "-3").splitlines()
    assert msgs[0] == "bay: receipt production (1 projects)"
    assert msgs[1].startswith("bay: up webapp production ")
    tracked = git(world["fleet"], "ls-files", "plans")
    assert f"{plan['plan_id']}.approved" in tracked


def test_force_needs_reason_and_logs_it(world: dict[str, Path], box: FakeBox) -> None:
    do_up(world)
    edit_app(world, 'volume = "data"', 'volume = "files"')
    assert cli(world, "up", "--force").exit_code != 0
    result = cli(world, "up", "--force", "--reason", "rehearsal", "--json")
    assert result.exit_code == 0, result.output
    assert lock_of(world)["envs"]["production"]["previous"]["force_reason"] == "rehearsal"


def test_force_never_overrides_blocked(world: dict[str, Path], box: FakeBox) -> None:
    edit_app(world, 'secrets = ["SESSION_SECRET"]', 'secrets = ["MISSING_ONE"]')
    result = cli(world, "up", "--force", "--reason", "x", "--json")
    assert result.exit_code == 20
    assert box.deploys == []


def test_stale_plan_refused(world: dict[str, Path], box: FakeBox) -> None:
    do_up(world)
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    saved = make(world)
    planmod.save(cx_of(world), saved)
    assert saved["verdict"] == "auto"

    # RUNNING moves: someone else deployed and the box now runs other containers
    box.container("webapp")["config_hash"] = "changed"
    with pytest.raises(applymod.Refused) as info:
        do_up(world, plan_id=saved["plan_id"])
    assert info.value.exit_code == 30
    assert "box changed" in " ".join(info.value.plan["stale"])

    result = cli(world, "up", "--plan-id", saved["plan_id"], "--json")
    assert result.exit_code == 30


def test_saved_plan_applies_when_nothing_moved(world: dict[str, Path], box: FakeBox) -> None:
    do_up(world)
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    saved = json.loads(cli(world, "plan", "--json").stdout)
    result = cli(world, "up", "--plan-id", saved["plan_id"], "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["plan_id"] == saved["plan_id"]


# ── rollback ────────────────────────────────────────────────────────────────


def test_rollback_restores_previous_pin(world: dict[str, Path], box: FakeBox) -> None:
    first = git(world["app"], "rev-parse", "HEAD")
    do_up(world)
    second = edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    do_up(world)
    record = lock_of(world)["envs"]["production"]
    assert record["commit"] == second and record["previous"]["commit"] == first

    result = cli(world, "rollback", "--json")
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    assert (doc["commit"], doc["previous_commit"]) == (first, second)
    raw = lock_of(world)
    assert raw["commit"] == first
    assert raw["envs"]["production"]["commit"] == first
    assert raw["envs"]["production"]["previous"]["commit"] == second  # the pins swapped
    services = (world["fleet"] / GENERATED_SERVICES).read_text()
    assert "LOG_LEVEL: info" in services
    assert (
        git(world["fleet"], "log", "--format=%s", "-2")
        .splitlines()[1]
        .startswith("bay: rollback webapp production ")
    )


def test_rollback_lists_code_it_kept(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S5: a rollback whose code move the box skipped says so: `code: kept <c> (<why>)`."""
    from bay_reconcile import codepin
    from bay_reconcile import receipt as box_receipt

    # The box: codepin runs on the code targets with a previous receipt from
    # before 2.1 (no commit), then the receipt records its report.
    class Images:
        def image_id(self, ref: str) -> str | None:
            return "id-now" if ref.endswith(":latest") else None

        def pull(self, ref: str) -> bool:
            return False

        def tag(self, source: str, target: str) -> None:
            raise AssertionError("nothing may move")

        def commit_tags(self, repo: str) -> list[str]:
            return []

        def container_image(self, name: str) -> str | None:
            return None

        def image_meta(self, ref: str) -> tuple[dict[str, str], list[str]]:
            return {}, []

        def labelled(self, repo: str) -> list[tuple[str, dict[str, str]]]:
            return []

    old_prev = {"containers": [{"name": "webapp", "image": "bay-testfleet-webapp:latest"}]}

    def deploy(cx: Context, box_env: str, *, config_files_root: Path | None = None,
               code_targets: Any = None, **kw: Any) -> None:
        box.deploy(cx, box_env, config_files_root=config_files_root, **kw)
        rows = [
            {**dict(t), "name": n, "image": "bay-testfleet-webapp:latest"}
            for n, t in (code_targets or {}).items()
        ]
        moves = codepin.plan_moves(rows, Images(), prev=old_prev)
        meta = {"code_moves": [m.to_dict() for m in moves]}
        box.receipts[box_env]["code_moves"] = box_receipt._code_moves(meta["code_moves"])

    monkeypatch.setattr(applymod, "default_deploy", deploy)
    _build_app(world)
    assert do_up(world)["result"] == "ok"
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    assert do_up(world)["result"] == "ok"
    _pre_2_2_lock(world)

    result = cli(world, "rollback", "--json")
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    assert doc["code_targets"] == {"webapp": {"source": "prev", "strict": False}}
    assert applymod.PREV_FALLBACK_NOTE in doc["notes"]
    assert doc["code_kept"] == [
        {
            "box": fake_host("box-1"),
            "container": "webapp",
            "reason": "the previous receipt names no commit for this container",
        }
    ]
    assert (
        "code: kept webapp (the previous receipt names no commit for this container)"
        in doc["notes"]
    )
    # The text output prints it too.
    edit_app(world, 'LOG_LEVEL = "debug"', 'LOG_LEVEL = "warn"')
    assert do_up(world)["result"] == "ok"
    _pre_2_2_lock(world)
    said = cli(world, "rollback")
    assert said.exit_code == 0, said.output
    assert "code: kept webapp (the previous receipt names no commit" in said.output


def _pre_2_2_lock(world: dict[str, Path]) -> None:
    """Drop ``previous.containers``, as a lock written before 2.2.0 has none."""
    raw = lock_of(world)
    raw["envs"]["production"]["previous"].pop("containers", None)
    lockfile.write(lockfile.lock_path(world["fleet"], "webapp"), raw)
    commit_all(world["fleet"], "a lock from before 2.2.0")


def test_receipt_records_code_moves() -> None:
    from bay_reconcile import receipt as box_receipt

    meta = {"env": "production", "box": "box-1", "reconcile_rc": 0}
    plain = box_receipt.build_receipt(meta=meta, bundle={}, report={"ok": True})
    assert "code_moves" not in plain
    moves = [{"name": "web", "status": "skipped", "detail": "why", "source": None}]
    rec = box_receipt.build_receipt(
        meta={**meta, "code_moves": moves}, bundle={}, report={"ok": True}
    )
    assert rec["code_moves"] == [{"name": "web", "status": "skipped", "detail": "why"}]
    text = (ROOT / "roles/container_lifecycle/tasks/reconcile.yml").read_text()
    assert "'code_moves': ((_codepin_result.stdout | from_json).moves" in text


def test_rollback_refuses_without_previous(world: dict[str, Path], box: FakeBox) -> None:
    result = cli(world, "rollback")
    assert result.exit_code != 0
    assert "no previous pin" in str(result.exception)


# ── risk table ──────────────────────────────────────────────────────────────

_WEB = {
    "image": "x:1",
    "env": {"clear": {"A": "1"}, "secret": ["S1", "S2"]},
    "volumes": ["webapp-data:/data"],
    "database": {"accessory": "postgres", "name": "webapp", "user": "webapp"},
}


def _with(**changes: Any) -> dict[str, Any]:
    entry = json.loads(json.dumps(_WEB))
    for key, value in changes.items():
        if value is None:
            entry.pop(key, None)
        else:
            entry[key] = value
    return entry


def _OWN(owner: str, container: str = "webapp") -> dict[str, Any]:  # noqa: N802
    return {"webapp-data": {"container": container, "owner": owner}}


@pytest.mark.parametrize(
    ("label", "old", "new", "expect"),
    [
        (
            "env var change",
            {"services": {"webapp": _WEB}},
            {"services": {"webapp": _with(env={"clear": {"A": "2"}, "secret": ["S1", "S2"]})}},
            {("container", "update", "safe")},
        ),
        (
            "volume rename",
            {"services": {"webapp": _WEB}},
            {"services": {"webapp": _with(volumes=["webapp-files:/data"])}},
            {("container", "update", "safe"), ("volume", "rename", "destructive")},
        ),
        (
            "volume removed",
            {"services": {"webapp": _WEB}},
            {"services": {"webapp": _with(volumes=None)}},
            {("container", "update", "safe"), ("volume", "remove", "destructive")},
        ),
        (
            "volume path change",
            {"services": {"webapp": _WEB}},
            {"services": {"webapp": _with(volumes=["webapp-data:/srv"])}},
            {("container", "update", "safe"), ("volume", "update", "safe")},
        ),
        (
            "database removed",
            {"services": {"webapp": _WEB}},
            {"services": {"webapp": _with(database=None)}},
            {("container", "update", "safe"), ("database", "remove", "destructive")},
        ),
        (
            "database renamed",
            {"services": {"webapp": _WEB}},
            {
                "services": {
                    "webapp": _with(
                        database={"accessory": "postgres", "name": "w2", "user": "webapp"}
                    )
                }
            },
            {("container", "update", "safe"), ("database", "rename", "destructive")},
        ),
        (
            "database user renamed",
            {"services": {"webapp": _WEB}},
            {
                "services": {
                    "webapp": _with(
                        database={"accessory": "postgres", "name": "webapp", "user": "w2"}
                    )
                }
            },
            {("container", "update", "safe"), ("database_user", "rename", "destructive")},
        ),
        (
            "secret removed while running",
            {"services": {"webapp": _WEB}},
            {"services": {"webapp": _with(env={"clear": {"A": "1"}, "secret": ["S1"]})}},
            {("container", "update", "safe"), ("secret", "remove", "destructive")},
        ),
        (
            "memory decreased",
            {"services": {"webapp": _with(mem_limit="1g")}},
            {"services": {"webapp": _with(mem_limit="128m")}},
            {("container", "update", "safe")},
        ),
        (
            "cpus limit added",
            {"services": {"webapp": _WEB}},
            {"services": {"webapp": _with(cpus=2)}},
            {("container", "update", "safe")},
        ),
        (
            "cpus limit changed",
            {"services": {"webapp": _with(cpus=2)}},
            {"services": {"webapp": _with(cpus=1.5)}},
            {("container", "update", "safe")},
        ),
        (
            "container removed",
            {"services": {"webapp": _WEB}},
            {"services": {}},
            {("container", "remove", "destructive")},
        ),
        (
            "container added",
            {"services": {}},
            {"services": {"webapp": _WEB}},
            {("container", "create", "safe")},
        ),
        (
            "resource change",
            {"accessories": {"postgres": {"image": "postgres:16"}}},
            {"accessories": {"postgres": {"image": "postgres:17"}}},
            {("resource", "update", "shared")},
        ),
        (
            "resource removed",
            {"accessories": {"postgres": {"image": "postgres:16"}}},
            {"accessories": {}},
            {("resource", "remove", "destructive")},
        ),
        (
            "other project change",
            {"services": {"other": {"image": "o:1"}}},
            {"services": {"other": {"image": "o:2"}}},
            {("container", "update", "shared")},
        ),
        (
            "webhook change",
            {"webhook": {"domain": "a.example.com"}},
            {"webhook": {"domain": "b.example.com"}},
            {("fleet", "update", "shared")},
        ),
        (
            "job added",
            {"services": {"webapp": _WEB}},
            {"services": {"webapp": _WEB},
             "jobs": {"webapp-job-x": {"of": "webapp", "schedule": "0 2 * * *", "command": "x"}}},
            {("job", "create", "safe")},
        ),
        (
            "job changed",
            {"jobs": {"webapp-job-x": {"of": "webapp", "schedule": "0 2 * * *", "command": "x"}}},
            {"jobs": {"webapp-job-x": {"of": "webapp", "schedule": "0 3 * * *", "command": "x"}}},
            {("job", "update", "safe")},
        ),
        (
            "job removed",
            {"jobs": {"webapp-job-x": {"of": "webapp", "schedule": "0 2 * * *", "command": "x"}}},
            {},
            {("job", "remove", "safe")},
        ),
        (
            "volume owner added to a volume that is mounted",
            {"services": {"webapp": _WEB}},
            {"services": {"webapp": _WEB}, "volume_owners": _OWN("1000")},
            {("volume", "update", "destructive")},
        ),
        (
            "volume owner changed on a volume that is mounted",
            {"services": {"webapp": _WEB}, "volume_owners": _OWN("1000")},
            {"services": {"webapp": _WEB}, "volume_owners": _OWN("1000:1000")},
            {("volume", "update", "destructive")},
        ),
        (
            "volume owner on a new volume",
            {"services": {}},
            {"services": {"webapp": _WEB}, "volume_owners": _OWN("1000")},
            {("container", "create", "safe"), ("volume", "update", "safe")},
        ),
        (
            "volume owner removed",
            {"services": {"webapp": _WEB}, "volume_owners": _OWN("1000")},
            {"services": {"webapp": _WEB}},
            {("volume", "update", "safe")},
        ),
        (
            "volume owner entry moves to another container only",
            {"services": {"webapp": _WEB}, "volume_owners": _OWN("1000")},
            {"services": {"webapp": _WEB}, "volume_owners": _OWN("1000", "worker")},
            set(),
        ),
    ],
)
def test_risk_classification(label: str, old: dict, new: dict, expect: set) -> None:
    steps = planmod.diff_steps(
        old, new, project="webapp", mine={"webapp"}, resources={"postgres"}, running={"webapp"}
    )
    assert {(s["kind"], s["action"], s["risk"]) for s in steps} == expect, label


def test_volume_owner_step_fields() -> None:
    """One ``volume`` step names the volume and the container of the entry, and the risk in words."""
    old = {"services": {"webapp": _WEB}}
    new = {"services": {"webapp": _WEB}, "volume_owners": _OWN("1000")}
    (step,) = planmod.diff_steps(
        old, new, project="webapp", mine={"webapp"}, resources=set(), running={"webapp"}
    )
    assert (step["kind"], step["action"], step["risk"]) == ("volume", "update", "destructive")
    assert (step["resource"], step["container"], step["project"]) == ("webapp-data", "webapp", "webapp")
    assert "volume webapp-data gets owner 1000" in step["reason"]
    assert "the file contents stay" in step["reason"]
    assert "bay rollback does not change the owner back" in step["reason"]

    (gone,) = planmod.diff_steps(
        new, old, project="webapp", mine={"webapp"}, resources=set(), running={"webapp"}
    )
    assert gone["risk"] == "safe"
    assert gone["reason"] == (
        "the owner of volume webapp-data is no longer set; Bay leaves the files as they are"
    )

    (fresh,) = planmod.diff_steps(
        {"services": {"webapp": _with(volumes=[])}},
        {"services": {"webapp": _WEB}, "volume_owners": _OWN("1000")},
        project="webapp", mine={"webapp"}, resources=set(), running={"webapp"},
    )[-1:]
    assert fresh["kind"] == "volume" and fresh["risk"] == "safe"
    assert fresh["reason"] == "new volume webapp-data gets owner 1000"


def test_cpus_change_is_named_in_the_container_step() -> None:
    steps = planmod.diff_steps(
        {"services": {"webapp": _with(cpus=2)}},
        {"services": {"webapp": _with(cpus=1.5)}},
        project="webapp",
        mine={"webapp"},
        resources=set(),
        running={"webapp"},
    )
    assert [(s["kind"], s["risk"], s["reason"]) for s in steps] == [
        ("container", "safe", "changed: cpus")
    ]


def test_secret_removed_from_a_stopped_container_is_safe() -> None:
    old = {"services": {"webapp": _WEB}}
    new = {"services": {"webapp": _with(env={"clear": {"A": "1"}, "secret": ["S1"]})}}
    steps = planmod.diff_steps(
        old, new, project="webapp", mine={"webapp"}, resources=set(), running=set()
    )
    assert ("secret", "safe") in {(s["kind"], s["risk"]) for s in steps}


def test_tailnet_allowlist_change_is_shared(world: dict[str, Path], box: FakeBox) -> None:
    do_up(world)
    path = world["fleet"] / "bay.fleet.toml"
    path.write_text(path.read_text().replace("100.64.0.0/10", "100.64.0.0/16"))
    plan = make(world)
    assert ("tailnet", "shared") in {(s["kind"], s["risk"]) for s in plan["steps"]}
    # The step reads the uncommitted bay.fleet.toml, so the fleet is dirty (since
    # 2.12 a blocker). Without that blocker the step needs an approval.
    assert plan["reason"] == "dirty"
    applymod._skip_run_blockers(None, plan, take_over=False, allow_dirty=True)
    assert plan["verdict"] == "approve"


_STEEL = """
[services.steel]
inherit = false
image = "ghcr.io/steel-dev/steel-browser:latest"
port = 3000
dns = ["1.1.1.1", "9.9.9.9"]
egress = "public"
"""


def test_egress_fleet_shows_in_the_plan_and_needs_an_approval(
    world: dict[str, Path], box: FakeBox
) -> None:
    """A firewall opening is never silent: added is a shared step, removed a safe one."""
    edit_app(world, 'domain = "webapp.example.com"\n',
             'domain = "webapp.example.com"\n' + _STEEL)
    assert do_up(world)["result"] == "ok"
    unchanged = make(world)
    assert not [s for s in unchanged["steps"] if "egress_fleet" in s["reason"]]

    edit_app(world, 'egress = "public"\n', 'egress = "public"\negress_fleet = "web"\n')
    added = make(world)
    fleet = [s for s in added["steps"] if "egress_fleet" in s["reason"]]
    assert [(s["container"], s["action"], s["risk"]) for s in fleet] == [
        ("webapp-steel", "update", "shared")]
    assert added["verdict"] == "approve" and added["exit_code"] == 10
    text = planmod.render(added)
    assert 'egress_fleet = "web" added: webapp-steel may open tcp 80 and 443' in text
    assert do_up(world, force=True, reason="crawler reads the fleet sites")["result"] == "ok"

    edit_app(world, 'egress_fleet = "web"\n', "")
    removed = make(world)
    fleet = [s for s in removed["steps"] if "egress_fleet" in s["reason"]]
    assert [(s["action"], s["risk"]) for s in fleet] == [("update", "safe")]
    assert removed["verdict"] == "auto"


def test_egress_ports_shows_in_the_plan_and_needs_an_approval(
    world: dict[str, Path], box: FakeBox
) -> None:
    """A firewall limit is never silent: added, changed and removed all need an approval."""
    edit_app(world, 'domain = "webapp.example.com"\n',
             'domain = "webapp.example.com"\n' + _STEEL)
    assert do_up(world)["result"] == "ok"
    unchanged = make(world)
    assert not [s for s in unchanged["steps"] if "egress_ports" in s["reason"]]

    edit_app(world, 'egress = "public"\n', 'egress = "public"\negress_ports = [80, 443]\n')
    added = make(world)
    ports = [s for s in added["steps"] if "egress_ports" in s["reason"]]
    assert [(s["container"], s["action"], s["risk"]) for s in ports] == [
        ("webapp-steel", "update", "shared")]
    assert added["verdict"] == "approve" and added["exit_code"] == 10
    assert "egress_ports added: webapp-steel may open new connections" in planmod.render(added)
    assert do_up(world, force=True, reason="limit the crawler ports")["result"] == "ok"

    edit_app(world, "[80, 443]", "[80, 443, 8080]")
    changed = make(world)
    ports = [s for s in changed["steps"] if "egress_ports" in s["reason"]]
    assert [(s["action"], s["risk"]) for s in ports] == [("update", "shared")]
    assert changed["verdict"] == "approve"
    assert do_up(world, force=True, reason="the crawler needs 8080")["result"] == "ok"

    edit_app(world, 'egress_ports = [80, 443, 8080]\n', "")
    removed = make(world)
    ports = [s for s in removed["steps"] if "egress_ports" in s["reason"]]
    assert [(s["action"], s["risk"]) for s in ports] == [("update", "shared")]
    assert removed["verdict"] == "approve"


# ── blockers ────────────────────────────────────────────────────────────────


def test_behind_remote_blocks(world: dict[str, Path], tmp_path: Path, box: FakeBox) -> None:
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(world["fleet"], "remote", "add", "origin", str(remote))
    git(world["fleet"], "push", "-q", "-u", "origin", "main")
    assert make(world)["fleet"]["behind"] is False

    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(remote), str(other))
    (other / "note.txt").write_text("x\n")
    commit_all(other, "elsewhere")
    git(other, "push", "-q", "origin", "main")

    plan = make(world)
    assert plan["fleet"]["behind"] is True
    assert plan["verdict"] == "blocked"
    assert any("behind its remote" in b for b in plan["blockers"])


def test_fleet_without_remote_is_never_behind(world: dict[str, Path], box: FakeBox) -> None:
    plan = make(world)
    assert plan["fleet"]["behind"] is False


def test_unreachable_commit_blocks(world: dict[str, Path], box: FakeBox) -> None:
    plan = make(world, at="0" * 12)
    assert plan["verdict"] == "blocked"
    assert any("not reachable" in b for b in plan["blockers"])


def test_invalid_bay_toml_blocks(world: dict[str, Path], box: FakeBox) -> None:
    edit_app(world, "port = 3000", 'port = "three"')
    plan = make(world)
    assert plan["verdict"] == "blocked"
    assert any("port" in b for b in plan["blockers"])


def test_dirty_fleet_blocks_and_allow_dirty_skips_only_that(
    world: dict[str, Path], box: FakeBox
) -> None:
    do_up(world)
    (world["fleet"] / "scratch.txt").write_text("uncommitted\n")
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    safe = make(world)
    assert safe["fleet"]["dirty"] is True and safe["verdict"] == "blocked"
    assert safe["reason"] == "dirty"
    assert [g["reason"] for g in safe["run_blockers"]] == ["dirty"]
    assert safe["run_blockers"][0]["paths"] == ["scratch.txt"]
    # The blocker text (the path list) is not hashed.
    assert planmod.body_sha256(safe) == safe["plan_sha256"]
    with pytest.raises(applymod.Refused) as err:
        do_up(world)
    assert err.value.reason == "dirty" and err.value.exit_code == 41
    up = do_up(world, allow_dirty=True)
    assert up["result"] == "ok" and up["allowed_dirty"] == ["scratch.txt"]

    # The stricter rule stays: a destructive step on a dirty fleet blocks, and
    # --allow-dirty does not skip it.
    edit_app(world, 'volume = "data"', 'volume = "files"')
    risky = make(world)
    assert risky["verdict"] == "blocked"
    assert any("a step is destructive" in b for b in risky["blockers"])
    with pytest.raises(applymod.Refused):
        do_up(world, allow_dirty=True, force=True, reason="test")


def test_a_dirty_fleet_does_not_stop_bay_approve(world: dict[str, Path], box: FakeBox) -> None:
    # A shared step on a dirty fleet: bay up --plan-id --allow-dirty runs it, so
    # the dirty run blocker must not stop the approval (found live: PITR switch-on).
    do_up(world)
    (world["fleet"] / "scratch.txt").write_text("uncommitted\n")
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    plan = make(world)
    plan["steps"] = [*plan["steps"], {**plan["steps"][0], "id": "sx", "risk": "shared"}]
    plan["plan_sha256"] = planmod.body_sha256(plan)
    planmod.decide(plan)
    assert plan["verdict"] == "blocked"
    assert [g["reason"] for g in plan["run_blockers"]] == ["dirty"]
    planmod.save(cx_of(world), plan)
    path = planmod.approve(cx_of(world), plan["plan_id"], "the fleet edit is a test")
    assert json.loads(path.read_text())["plan_sha256"] == plan["plan_sha256"]

    # Any other blocker still refuses.
    plan["blockers"] = [*plan["blockers"], "a step is destructive and the fleet is dirty"]
    plan["plan_sha256"] = planmod.body_sha256(plan)
    planmod.save(cx_of(world), plan)
    from bay_cli.errors import BayError

    with pytest.raises(BayError, match="an approval cannot fix that"):
        planmod.approve(cx_of(world), plan["plan_id"], "no")


def test_dirty_project_is_recorded_not_gated(world: dict[str, Path], box: FakeBox) -> None:
    (world["app"] / "wip.txt").write_text("x\n")
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"', commit=False)
    plan = make(world)
    assert plan["wanted"]["dirty"] is True and plan["verdict"] == "auto"
    # the uncommitted edit is not part of WANTED
    assert all("debug" not in json.dumps(s) for s in plan["steps"])


def test_hand_written_services_file_needs_import(world: dict[str, Path], box: FakeBox) -> None:
    target = world["fleet"] / GENERATED_SERVICES
    target.write_text("---\nservices: {}\naccessories: {}\n")
    plan = make(world)
    assert plan["verdict"] == "blocked"
    assert any("bay import" in b for b in plan["blockers"])


# ── up, show and HALF ───────────────────────────────────────────────────────


def test_up_writes_lock_compiles_and_commits(world: dict[str, Path], box: FakeBox) -> None:
    head = git(world["app"], "rev-parse", "HEAD")
    result = cli(world, "up", "--json")
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    raw = lock_of(world)
    assert raw["commit"] == head
    record = raw["envs"]["production"]
    assert record["result"] == "ok" and record["box"] == "box-1"
    assert record["last_receipt_sha256"] and record["deployed_at"]
    assert box.deploys == ["production"]
    services = (world["fleet"] / GENERATED_SERVICES).read_text()
    assert services.startswith("# GENERATED by bay compile.")
    assert git(world["fleet"], "rev-parse", "HEAD") == doc["receipt_commit"]
    assert git(world["fleet"], "status", "--porcelain") == ""
    # `applied` is what the box did, from the receipt. The box had no receipt
    # before, so both containers are new.
    assert doc["applied"] == [
        {"box": fake_host("box-1"), "container": "postgres", "action": "create", "healthy": True},
        {"box": fake_host("box-1"), "container": "webapp", "action": "create", "healthy": True},
    ]

    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    again = json.loads(cli(world, "up", "--json").stdout)
    assert again["applied"] == [
        {"box": fake_host("box-1"), "container": "webapp", "action": "recreate", "healthy": True}
    ]
    assert [s["container"] for s in again["steps"]] == ["webapp"]


def test_up_json_leaves_out_a_receipt_from_an_earlier_deploy(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    do_up(world)
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')

    def broken(cx: Context, box_env: str, **_: Any) -> None:
        from bay_cli.errors import BayError

        raise BayError("the deploy stopped before the box wrote a receipt")

    monkeypatch.setattr(applymod, "default_deploy", broken)
    result = cli(world, "up", "--json")
    assert result.exit_code == 1
    doc = json.loads(result.stdout)
    assert doc["result"] == "failed" and doc["applied"] == []
    assert any("192.0.2.11: the receipt is not from this deploy" in n for n in doc["notes"])


def test_half_status_after_failed_deploy(world: dict[str, Path], box: FakeBox) -> None:
    do_up(world)
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    box.fail = True
    result = cli(world, "up")
    assert result.exit_code == 1
    raw = lock_of(world)
    assert raw["envs"]["production"]["result"] == "failed"
    assert raw["commit"] == git(world["app"], "rev-parse", "HEAD")  # the pin moved

    shown = json.loads(cli(world, "show", "--json").stdout)
    assert shown["envs"][0]["status"] == "HALF"


def test_show_statuses(world: dict[str, Path], box: FakeBox) -> None:
    shown = json.loads(cli(world, "show", "--json").stdout)
    assert shown["envs"][0]["status"] == "unknown"

    do_up(world)
    shown = json.loads(cli(world, "show", "--json").stdout)
    assert shown["envs"][0]["status"] == "ok", shown["envs"][0]["reason"]

    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    shown = json.loads(cli(world, "show", "--json").stdout)
    assert shown["envs"][0]["status"] == "behind"

    box.container("webapp")["image"] = "other:9"
    shown = json.loads(cli(world, "show", "--json").stdout)
    assert shown["envs"][0]["status"] == "drift"

    human = cli(world, "show")
    assert human.exit_code == 0 and "WANTED" in human.stdout and "drift" in human.stdout
    offline = json.loads(cli(world, "show", "--json", "--no-remote").stdout)
    assert offline["envs"][0]["status"] == "unknown"


def test_another_projects_deploy_does_not_make_the_plan_stale(
    world: dict[str, Path], box: FakeBox
) -> None:
    do_up(world)
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    saved = make(world)
    planmod.save(cx_of(world), saved)
    box.receipts["production"]["containers"].append(
        {
            "name": "someone-else",
            "image": "y:1",
            "config_hash": "z",
            "action": "create",
            "healthy": True,
        }
    )
    again = planmod.recheck(project(world), saved, planmod.PlanOptions())
    assert again["stale"] == [] and again["verdict"] == "auto"


def _quiet_check(world: dict[str, Path]) -> tuple[Any, list[Path]]:
    calls: list[Path] = []

    def check(cx: Context, box_env: str, services_file: Path) -> list[dict[str, Any]] | None:
        calls.append(services_file)
        return _box_report(("webapp", "noop", []))

    return check, calls


def test_recheck_keeps_saved_box_check(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    do_up(world)
    check, _ = _quiet_check(world)
    saved = planmod.make_plan(
        project(world), planmod.PlanOptions(box_check=True), check_box=check
    )
    assert saved["box_checked"] is True

    seen: list[planmod.PlanOptions] = []
    real = planmod.make_plan

    def spy(proj: Any, opts: planmod.PlanOptions, **kw: Any) -> dict[str, Any]:
        seen.append(opts)
        return real(proj, opts, **kw)

    monkeypatch.setattr(planmod, "make_plan", spy)
    planmod.recheck(
        project(world), saved, planmod.PlanOptions(box_check=False), check_box=check
    )
    assert [o.box_check for o in seen] == [True]

    unchecked = real(project(world), planmod.PlanOptions())
    planmod.recheck(project(world), unchecked, planmod.PlanOptions(box_check=False))
    assert [o.box_check for o in seen] == [True, False]


def test_stale_reason_names_the_changed_key(world: dict[str, Path], box: FakeBox) -> None:
    do_up(world)
    saved = make(world)
    fresh = make(world)
    fresh["box_checked"] = True
    fresh["plan_id"] = "0" * 12
    reasons = planmod.stale_reasons(saved, fresh)
    assert reasons == ["the plan inputs changed since the plan: box_checked"]
    assert not any("?" in r for r in reasons)

    fresh = dict(saved, plan_id="0" * 12)
    assert planmod.stale_reasons(saved, fresh) == ["plan id differs but no input changed"]


def test_notes_do_not_change_the_plan_id(world: dict[str, Path], box: FakeBox) -> None:
    do_up(world)
    saved = make(world)
    changed = dict(saved, notes=[*saved["notes"], "something to read"])
    assert planmod.body_sha256(changed) == saved["plan_sha256"]


def test_up_with_a_box_checked_plan_id_is_not_stale(world: dict[str, Path], box: FakeBox) -> None:
    do_up(world)
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    check, calls = _quiet_check(world)
    saved = planmod.make_plan(
        project(world), planmod.PlanOptions(box_check=True), check_box=check
    )
    assert saved["box_checked"] is True and saved["verdict"] == "auto"
    planmod.save(cx_of(world), saved)
    planmod.approve(cx_of(world), saved["plan_id"], "checked on the box")

    result = applymod.up(
        project(world), planmod.PlanOptions(), plan_id=saved["plan_id"], check_box=check
    )
    assert len(calls) == 2
    assert result["plan_id"] == saved["plan_id"]


def test_project_flag_works_from_anywhere(
    world: dict[str, Path], tmp_path: Path, box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    result = cli(world, "plan", "--project", "webapp", "--json", cwd=elsewhere)
    assert result.exit_code == 0, result.output
    # No bay.toml, no --project and no fleet: refused. (With a fleet, a
    # project-less plan covers the whole environment, see
    # test_projectless_plan_covers_whole_env.) The fleet sits in tmp_path, next
    # to "elsewhere": discovery step 5b would find it. A home directory inside
    # tmp_path makes tmp_path a parent of home, which step 5b never searches.
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    old = Path.cwd()
    os.chdir(elsewhere)
    try:
        outside = runner.invoke(app, ["plan", "--json"])
    finally:
        os.chdir(old)
    assert outside.exit_code != 0
    assert "no bay.toml" in json.loads(outside.stdout)["error"]  # still one JSON document


def test_up_from_a_second_clone_notes_the_checkout(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(world["app"]), str(clone))
    plan = json.loads(cli(world, "plan", "--json", cwd=clone).stdout)
    assert any("but the fleet reads the project from" in n for n in plan["notes"])


# ── plan JSON, secrets, words ───────────────────────────────────────────────


def test_plan_json_validates_against_schema(world: dict[str, Path], box: FakeBox) -> None:
    jsonschema.validate(make(world), PLAN_SCHEMA)
    do_up(world)
    edit_app(world, 'volume = "data"', 'volume = "files"')
    plan = json.loads(cli(world, "plan", "--json").stdout)
    jsonschema.validate(plan, PLAN_SCHEMA)
    saved = json.loads((world["fleet"] / "plans" / f"{plan['plan_id']}.json").read_text())
    assert saved["plan_sha256"] == planmod.body_sha256(saved)
    assert saved["plan_id"] == saved["plan_sha256"][:12]


def test_plan_id_is_deterministic(world: dict[str, Path], box: FakeBox) -> None:
    assert make(world)["plan_id"] == make(world)["plan_id"]


def test_no_secret_value_in_plan_output(world: dict[str, Path], box: FakeBox) -> None:
    do_up(world)
    edit_app(world, 'secrets = ["SESSION_SECRET"]', "secrets = []")
    for args in (("plan", "--json"), ("plan",), ("show", "--json"), ("show",)):
        result = cli(world, *args)
        assert SENTINEL not in result.stdout, args
        assert SENTINEL not in (result.stderr if result.stderr_bytes else ""), args
    for path in (world["fleet"] / "plans").iterdir():
        assert SENTINEL not in path.read_text()
    assert SENTINEL not in json.dumps(lock_of(world))


def test_plan_output_uses_allowed_words(world: dict[str, Path], box: FakeBox) -> None:
    do_up(world)
    edit_app(world, 'volume = "data"', 'volume = "files"')
    plan = make(world)
    text = planmod.render(plan)
    words = " ".join([*plan["notes"], *plan["blockers"], *(s["reason"] for s in plan["steps"])])
    assert not BANNED.search(text), BANNED.search(text)
    assert not BANNED.search(words), BANNED.search(words)
    assert not BANNED.search(json.dumps(list(plan))), "a plan key uses a banned word"


# ── init ────────────────────────────────────────────────────────────────────


def test_init_writes_a_valid_draft_and_registers(
    tmp_path: Path, world: dict[str, Path], box: FakeBox
) -> None:
    from bay_cli import bay_toml

    repo = tmp_path / "shopfront"
    repo.mkdir()
    (repo / "Dockerfile").write_text("FROM node:22\nEXPOSE 4321\n")
    (repo / "package.json").write_text('{"scripts": {"start": "node index.js"}}')
    git(repo, "init", "-q")
    git(repo, "remote", "add", "origin", "git@example.com:acme/shopfront.git")
    commit_all(repo, "app")

    result = cli(world, "init", "--json", cwd=repo)
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    draft = bay_toml.load(repo / "bay.toml")
    assert bay_toml.validate(draft) == []
    assert draft["port"] == 4321 and draft["access"]["mode"] == "public"
    assert draft["deploy"]["production"] == {"box": "box-1", "domain": "shopfront.example.com"}
    raw = lockfile.read(lockfile.lock_path(world["fleet"], "shopfront"))
    assert raw is not None and raw["commit"] is None
    assert raw["repo"] == "git@example.com:acme/shopfront.git"
    assert "local_path" not in raw and raw["lock_version"] == 2
    assert raw["toml_path"] == "bay.toml"
    assert git(world["fleet"], "log", "-1", "--format=%s") == "bay: init shopfront"
    assert doc["fleet_commit"] == git(world["fleet"], "rev-parse", "HEAD")

    # an unpinned project is left out of other projects' plans
    plan = make(world)
    assert all("shopfront" not in json.dumps(s) for s in plan["steps"])

    # and the name is taken now
    (repo / "bay.toml").unlink()
    again = cli(world, "init", cwd=repo)
    assert again.exit_code != 0 and "already exists" in str(again.exception)


def test_init_refuses_a_name_that_differs_from_bay_toml(
    world: dict[str, Path], box: FakeBox
) -> None:
    result = cli(world, "init", "--name", "fresh")
    assert_conflict(result, "does not match")
    assert "comes from bay.toml" in (result.exception.hint or "")  # type: ignore[union-attr]


# ── init with a bay.toml that is already there ──────────────────────────────

HAND_TOML = """\
name = "handmade"
fleet = "testfleet"
image = "ghcr.io/acme/handmade:1"
port = 3000

[access]
mode = "public"

[deploy.production]
box = "box-1"
domain = "handmade.example.com"
"""


def hand_repo(
    tmp_path: Path,
    text: str = HAND_TOML,
    *,
    rel: str = "bay.toml",
    folder: str = "handmade",
    commit: bool = True,
    origin: bool = True,
) -> Path:
    """An app repo with a hand-written bay.toml and an origin remote (a bare repo)."""
    repo = tmp_path / folder
    repo.mkdir()
    git(repo, "init", "-q")
    if origin:
        remote = tmp_path / "remotes" / f"{folder}.git"
        remote.parent.mkdir(exist_ok=True)
        git(tmp_path, "init", "-q", "--bare", str(remote))
        git(repo, "remote", "add", "origin", str(remote))
    (repo / "README.md").write_text("app\n")
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    if commit:
        target.write_text(text)
        commit_all(repo, "app")
    else:
        commit_all(repo, "app")
        target.write_text(text)
    return repo


def test_init_registers_an_existing_bay_toml(
    tmp_path: Path, world: dict[str, Path], box: FakeBox
) -> None:
    repo = hand_repo(tmp_path)
    before = (repo / "bay.toml").read_bytes()
    fleet_head = git(world["fleet"], "rev-parse", "HEAD")

    result = cli(world, "init", "--json", cwd=repo)
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    assert (repo / "bay.toml").read_bytes() == before
    assert git(repo, "status", "--porcelain") == ""
    assert doc["drafted"] is False
    assert doc["project"] == "handmade" and doc["fleet"] == "testfleet"
    assert doc["env"] is None and doc["box"] is None and doc["domain"] is None
    assert doc["warnings"] == []
    assert doc["toml_path"] == "bay.toml"
    raw = lockfile.read(lockfile.lock_path(world["fleet"], "handmade"))
    assert raw is not None and raw["commit"] is None
    assert raw["repo"] == git(repo, "remote", "get-url", "origin")
    assert raw["toml_path"] == "bay.toml" and "local_path" not in raw
    # the lock is the one the draft path writes for the same repo
    assert raw == lockfile.new_lock("handmade", repo=raw["repo"], toml_path="bay.toml")
    assert git(world["fleet"], "log", "-1", "--format=%s") == "bay: init handmade"
    assert git(world["fleet"], "rev-parse", "HEAD") != fleet_head
    assert doc["fleet_commit"] == git(world["fleet"], "rev-parse", "HEAD")
    assert git(world["fleet"], "status", "--porcelain") == ""


def test_init_existing_bay_toml_human_output(
    tmp_path: Path, world: dict[str, Path], box: FakeBox
) -> None:
    repo = hand_repo(tmp_path)
    result = cli(world, "init", cwd=repo)
    assert result.exit_code == 0, result.output
    out = result.output
    assert "registered handmade in fleet testfleet (commit " in out
    assert "left as it is" in out
    assert "Next: commit and push bay.toml, then run `bay plan`." in out
    assert "wrote" not in out


def test_init_existing_bay_toml_in_a_monorepo(
    tmp_path: Path, world: dict[str, Path], box: FakeBox
) -> None:
    rel = "services/api/bay.toml"
    repo = hand_repo(tmp_path, HAND_TOML.replace("handmade", "api"), rel=rel, folder="mono")
    before = (repo / rel).read_bytes()
    result = cli(world, "init", "--toml-path", rel, "--json", cwd=repo)
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    assert doc["project"] == "api" and doc["toml_path"] == rel and doc["drafted"] is False
    raw = lockfile.read(lockfile.lock_path(world["fleet"], "api"))
    assert raw is not None and raw["toml_path"] == rel
    assert (repo / rel).read_bytes() == before
    assert not (repo / "bay.toml").exists()


def test_init_existing_bay_toml_picks_the_fleet_from_its_fleet_line(
    tmp_path: Path, world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No --fleet, no BAY_FLEET: the fleet = line finds the fleet under the config dir."""
    fleets = tmp_path / "home" / ".config" / "bay" / "fleets"
    fleets.mkdir(parents=True)
    (fleets / "testfleet").symlink_to(world["fleet"])
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    repo = hand_repo(tmp_path)
    old = Path.cwd()
    os.chdir(repo)
    try:
        result = runner.invoke(app, ["init", "--json"])
    finally:
        os.chdir(old)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["fleet"] == "testfleet"
    assert lockfile.read(lockfile.lock_path(world["fleet"], "handmade")) is not None


def assert_conflict(result: Any, text: str) -> None:
    from bay_cli.errors import ErrorCode

    assert result.exit_code != 0
    assert getattr(result.exception, "code", None) == ErrorCode.CONFLICT, result.output
    assert text in str(result.exception)


def _nothing_written(world: dict[str, Path], repo: Path, name: str, head: str) -> None:
    assert lockfile.read(lockfile.lock_path(world["fleet"], name)) is None
    assert git(world["fleet"], "rev-parse", "HEAD") == head
    assert git(world["fleet"], "status", "--porcelain") == ""
    assert git(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize(
    "broken, needle",
    [
        ('name = "handmade"\nfleet = ', "not valid TOML"),
        (HAND_TOML.replace('mode = "public"', 'mode = "sideways"'), "access.mode"),
        (HAND_TOML + "\nbogus_key = 1\n", "bogus_key"),
    ],
    ids=["syntax", "rule", "unknown-key"],
)
def test_init_refuses_an_invalid_bay_toml(
    tmp_path: Path, world: dict[str, Path], box: FakeBox, broken: str, needle: str
) -> None:
    repo = hand_repo(tmp_path, broken)
    head = git(world["fleet"], "rev-parse", "HEAD")
    result = cli(world, "init", cwd=repo)
    assert result.exit_code != 0
    assert needle in str(result.exception)
    assert "bay toml validate" in (result.exception.hint or "")  # type: ignore[union-attr]
    assert (repo / "bay.toml").read_text() == broken
    _nothing_written(world, repo, "handmade", head)


def test_init_refuses_a_name_that_is_not_the_bay_toml_name(
    tmp_path: Path, world: dict[str, Path], box: FakeBox
) -> None:
    repo = hand_repo(tmp_path)
    head = git(world["fleet"], "rev-parse", "HEAD")
    result = cli(world, "init", "--name", "other", cwd=repo)
    assert_conflict(result, "does not match")
    assert "comes from bay.toml" in (result.exception.hint or "")  # type: ignore[union-attr]
    _nothing_written(world, repo, "handmade", head)
    _nothing_written(world, repo, "other", head)
    # the same name is fine
    same = cli(world, "init", "--name", "handmade", cwd=repo)
    assert same.exit_code == 0, same.output


def test_init_refuses_a_fleet_line_that_names_another_fleet(
    tmp_path: Path, world: dict[str, Path], box: FakeBox
) -> None:
    repo = hand_repo(tmp_path, HAND_TOML.replace('fleet = "testfleet"', 'fleet = "elsewhere"'))
    head = git(world["fleet"], "rev-parse", "HEAD")
    result = cli(world, "init", cwd=repo)
    assert_conflict(result, "elsewhere")
    assert "testfleet" in str(result.exception)
    _nothing_written(world, repo, "handmade", head)


@pytest.mark.parametrize("flags", [["--box", "box-1"], ["--domain", "x.example.com"]])
def test_init_refuses_box_and_domain_with_a_bay_toml(
    tmp_path: Path, world: dict[str, Path], box: FakeBox, flags: list[str]
) -> None:
    repo = hand_repo(tmp_path)
    head = git(world["fleet"], "rev-parse", "HEAD")
    result = cli(world, "init", *flags, cwd=repo)
    assert result.exit_code != 0
    assert flags[0] in str(result.exception) and "Edit" in (result.exception.hint or "")  # type: ignore[union-attr]
    _nothing_written(world, repo, "handmade", head)


def test_init_existing_bay_toml_already_registered(
    tmp_path: Path, world: dict[str, Path], box: FakeBox
) -> None:
    repo = hand_repo(tmp_path)
    assert cli(world, "init", cwd=repo).exit_code == 0
    head = git(world["fleet"], "rev-parse", "HEAD")
    again = cli(world, "init", cwd=repo)
    assert_conflict(again, "already registered")
    assert "bay plan" in (again.exception.hint or "")  # type: ignore[union-attr]
    assert git(world["fleet"], "rev-parse", "HEAD") == head
    # a project folder in the fleet counts as registered too
    other = hand_repo(tmp_path, HAND_TOML.replace("handmade", "infleet"), folder="infleet")
    (world["fleet"] / "projects" / "infleet").mkdir()
    refused = cli(world, "init", cwd=other)
    assert_conflict(refused, "already registered")


def test_init_existing_bay_toml_warns_when_it_is_not_committed(
    tmp_path: Path, world: dict[str, Path], box: FakeBox
) -> None:
    untracked = hand_repo(tmp_path, commit=False)
    result = cli(world, "init", "--json", cwd=untracked)
    assert result.exit_code == 0, result.output
    warnings = json.loads(result.stdout)["warnings"]
    assert len(warnings) == 1 and "commit and push" in warnings[0]

    edited = hand_repo(tmp_path, folder="edited", text=HAND_TOML.replace("handmade", "edited"))
    (edited / "bay.toml").write_text(
        (edited / "bay.toml").read_text().replace("port = 3000", "port = 3001")
    )
    result = cli(world, "init", "--json", cwd=edited)
    assert result.exit_code == 0, result.output
    assert "commit and push" in json.loads(result.stdout)["warnings"][0]


def test_init_existing_bay_toml_warns_about_an_unknown_box(
    tmp_path: Path, world: dict[str, Path], box: FakeBox
) -> None:
    text = HAND_TOML.replace('box = "box-1"', 'box = "box-9"')
    repo = hand_repo(tmp_path, text)
    result = cli(world, "init", "--json", cwd=repo)
    assert result.exit_code == 0, result.output
    warnings = json.loads(result.stdout)["warnings"]
    assert len(warnings) == 1
    assert "deploy.production" in warnings[0] and "box-9" in warnings[0]
    assert lockfile.read(lockfile.lock_path(world["fleet"], "handmade")) is not None


def test_init_existing_bay_toml_still_needs_an_origin(
    tmp_path: Path, world: dict[str, Path], box: FakeBox
) -> None:
    repo = hand_repo(tmp_path, origin=False)
    head = git(world["fleet"], "rev-parse", "HEAD")
    result = cli(world, "init", cwd=repo)
    assert result.exit_code != 0 and "no origin remote" in str(result.exception)
    _nothing_written(world, repo, "handmade", head)


def test_init_draft_reports_drafted_and_the_choices(
    tmp_path: Path, world: dict[str, Path], box: FakeBox
) -> None:
    repo = tmp_path / "plain"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "remote", "add", "origin", "git@example.com:acme/plain.git")
    (repo / "README.md").write_text("app\n")
    commit_all(repo, "app")
    result = cli(world, "init", "--json", cwd=repo)
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    assert doc["drafted"] is True
    assert (doc["env"], doc["box"], doc["domain"]) == ("production", "box-1", "plain.example.com")
    human = cli(world, "init", "--name", "plain2", "--toml-path", "p2/bay.toml", cwd=repo)
    assert human.exit_code == 0, human.output
    assert "wrote" in human.output and "Next: check bay.toml, commit it" in human.output


# ── live ────────────────────────────────────────────────────────────────────


@pytest.mark.skipif(
    os.environ.get("BAY_LIVE_E2E") != "1",
    reason="live run against a throwaway box; set BAY_LIVE_E2E=1 (run in S09)",
)
def test_live_plan_up_roundtrip() -> None:
    """Plan, up, show and rollback a throwaway project on a throwaway test box.

    Needs BAY_LIVE_FLEET (the test fleet dir) and BAY_LIVE_APP (an app
    repo with a bay.toml registered in that fleet, two commits deep).
    """
    fleet = Path(os.environ["BAY_LIVE_FLEET"])
    app_repo = Path(os.environ["BAY_LIVE_APP"])
    old = Path.cwd()
    os.chdir(app_repo)
    try:
        plan = runner.invoke(app, ["--fleet", str(fleet), "plan", "--json"])
        assert plan.exit_code in (0, 10), plan.output
        up = runner.invoke(app, ["--fleet", str(fleet), "up", "--json"])
        assert up.exit_code == 0, up.output
        shown = json.loads(runner.invoke(app, ["--fleet", str(fleet), "show", "--json"]).stdout)
        assert all(e["status"] in ("ok", "behind") for e in shown["envs"])
    finally:
        os.chdir(old)


# ── coordinator rulings: push, compile at the pin, in-fleet projects, clean JSON ─


def _with_remote(world: dict[str, Path], tmp_path: Path) -> Path:
    remote = tmp_path / "fleet-remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(world["fleet"], "remote", "add", "origin", str(remote))
    git(world["fleet"], "push", "-q", "-u", "origin", "main")
    return remote


def test_up_pushes_the_fleet(world: dict[str, Path], tmp_path: Path, box: FakeBox) -> None:
    remote = _with_remote(world, tmp_path)
    doc = json.loads(cli(world, "up", "--json").stdout)
    assert doc["pushed"] is True and doc["push_error"] is None
    assert git(remote, "rev-parse", "main") == doc["receipt_commit"]


def test_no_push_leaves_the_remote(world: dict[str, Path], tmp_path: Path, box: FakeBox) -> None:
    remote = _with_remote(world, tmp_path)
    before = git(remote, "rev-parse", "main")
    doc = json.loads(cli(world, "up", "--json", "--no-push").stdout)
    assert doc["pushed"] is False
    assert git(remote, "rev-parse", "main") == before


def test_refused_claim_push_stops_before_the_box(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    # Since 2.12 bay up pushes its fleet commit before the deploy (the claim).
    # A remote that refuses every push stops the run there: nothing deployed,
    # the fleet commit undone.
    remote = _with_remote(world, tmp_path)
    head = git(world["fleet"], "rev-parse", "HEAD")
    hook = remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho refused by test >&2\nexit 1\n")
    hook.chmod(0o755)
    result = cli(world, "up", "--json")
    assert result.exit_code == 42, result.output
    doc = json.loads(result.stdout)
    assert doc["reason"] == "claim_refused" and doc["box_touched"] is False
    assert box.deploys == []
    assert git(world["fleet"], "rev-parse", "HEAD") == head
    assert "production" not in lock_of(world)["envs"]


def test_failed_deploy_is_still_pushed(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    remote = _with_remote(world, tmp_path)
    box.fail = True
    result = cli(world, "up", "--json")
    assert result.exit_code == 1
    doc = json.loads(result.stdout)
    assert doc["result"] == "failed" and doc["pushed"] is True
    assert git(remote, "rev-parse", "main") == doc["receipt_commit"]


def test_compile_reads_the_pinned_commit(world: dict[str, Path], box: FakeBox) -> None:
    do_up(world)
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')  # committed, not pinned
    pinned = runner.invoke(app, ["compile", "--fleet", str(world["fleet"]), "--check"])
    assert pinned.exit_code == 0, pinned.output
    # --working-tree reads the checkout you stand in as it is.
    live = cli(world, "compile", "--check", "--working-tree")
    assert live.exit_code == 1 and "LOG_LEVEL: debug" in live.output


def test_compile_skips_an_unpinned_project_with_a_note(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    do_up(world)
    other = tmp_path / "other"
    other.mkdir()
    (other / "bay.toml").write_text(
        APP_TOML.replace("webapp", "other").replace('needs = ["postgres"]\n', "")
    )
    git(other, "init", "-q")
    commit_all(other, "app")
    lockfile.write(
        lockfile.lock_path(world["fleet"], "other"),
        lockfile.new_lock("other", repo=str(other)),
    )
    result = runner.invoke(app, ["compile", "--fleet", str(world["fleet"]), "--check"])
    assert result.exit_code == 0, result.output
    assert "other has no pinned commit yet" in result.stderr


STATUS_TOML = """\
name = "status"
fleet = "testfleet"
image = "ghcr.io/acme/status:1"
port = 8080
health = "none"

[env]
MODE = "one"

[access]
mode = "public"

[deploy.production]
domain = "status.example.com"
"""


def _in_fleet(world: dict[str, Path]) -> Path:
    path = world["fleet"] / "projects" / "status" / "bay.toml"
    path.parent.mkdir()
    path.write_text(STATUS_TOML)
    commit_all(world["fleet"], "add status")
    return path


def _edit_in_fleet(path: Path, world: dict[str, Path], old: str, new: str) -> str:
    path.write_text(path.read_text().replace(old, new))
    return commit_all(world["fleet"], f"status {new}")


def test_in_fleet_project_plan_up_show_rollback(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    path = _in_fleet(world)
    first = git(world["fleet"], "log", "-1", "--format=%H", "--", "projects/status")
    anywhere = tmp_path / "anywhere"
    anywhere.mkdir()

    def run(*args: str) -> Any:
        if args[0] == "show":
            return cli(world, "show", "status", *args[1:], cwd=anywhere)
        return cli(world, *args, "--project", "status", cwd=anywhere)

    plan = json.loads(run("plan", "--json").stdout)
    assert plan["verdict"] == "auto" and plan["wanted"]["commit"] == first
    jsonschema.validate(plan, PLAN_SCHEMA)
    assert {(s["container"], s["action"]) for s in plan["steps"]} == {("status", "create")}

    up = run("up", "--json")
    assert up.exit_code == 0, up.output
    raw = lockfile.read(lockfile.lock_path(world["fleet"], "status"))
    assert raw is not None
    assert raw["repo"] is None and "local_path" not in raw and raw["commit"] == first
    assert json.loads(run("show", "--json").stdout)["envs"][0]["status"] == "ok"

    path.write_text(path.read_text().replace('MODE = "one"', 'MODE = "two"'))
    shown = json.loads(run("show", "--json").stdout)
    assert shown["wanted"]["dirty"] is True and shown["envs"][0]["status"] == "ok"
    second = commit_all(world["fleet"], "status two")
    assert json.loads(run("show", "--json").stdout)["envs"][0]["status"] == "behind"

    assert run("up", "--json").exit_code == 0
    raw = lockfile.read(lockfile.lock_path(world["fleet"], "status"))
    assert raw is not None and raw["commit"] == second
    assert "MODE: two" in (world["fleet"] / GENERATED_SERVICES).read_text()

    back = run("rollback", "--json")
    assert back.exit_code == 0, back.output
    raw = lockfile.read(lockfile.lock_path(world["fleet"], "status"))
    assert raw is not None and raw["commit"] == first
    assert raw["envs"]["production"]["previous"]["commit"] == second
    assert "MODE: one" in (world["fleet"] / GENERATED_SERVICES).read_text()
    # the fleet file still says two, so WANTED is ahead of the pin again
    assert json.loads(run("show", "--json").stdout)["envs"][0]["status"] == "behind"


def test_in_fleet_project_with_no_lock_is_read_at_fleet_head(
    world: dict[str, Path], box: FakeBox
) -> None:
    do_up(world)
    path = _in_fleet(world)
    path.write_text(path.read_text().replace('MODE = "one"', 'MODE = "uncommitted"'))
    plan = make(world)
    assert any("status lives in the fleet" in n for n in plan["notes"])
    with planmod.compiled_fleet(cx_of(world)) as comp:
        assert comp.result is not None, comp.errors
        assert comp.result.services["status"]["env"]["clear"]["MODE"] == "one"
    # Another project's new container keeps its own risk and names its project.
    assert ("status", "safe", "status") in {
        (s["container"], s["risk"], s["project"]) for s in plan["steps"]
    }


def _noisy_deploy(box: FakeBox) -> Any:
    def deploy(cx: Context, box_env: str, **kw: Any) -> None:
        print("ANSIBLE-PRINT-NOISE")
        subprocess.run(["echo", "ANSIBLE-CHILD-NOISE"], stdout=sys.stdout, check=True)
        box.deploy(cx, box_env, **kw)

    return deploy


def test_json_stdout_is_one_document(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    def deploy(cx: Context, box_env: str, **kw: Any) -> None:
        print("ANSIBLE-PRINT-NOISE")
        box.deploy(cx, box_env, **kw)

    monkeypatch.setattr(applymod, "default_deploy", deploy)
    result = cli(world, "up", "--json")
    assert result.exit_code == 0, result.output
    json.loads(result.stdout)  # nothing else on stdout
    assert "ANSIBLE-PRINT-NOISE" in result.stderr
    for args in (("plan", "--json"), ("show", "--json")):
        json.loads(cli(world, *args).stdout)


def test_log_file_takes_progress_and_child_output(
    world: dict[str, Path], tmp_path: Path, box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(applymod, "default_deploy", _noisy_deploy(box))
    log = tmp_path / "up.log"
    log.write_text("earlier run\n")
    result = cli(world, "up", "--json", "--log", str(log))
    assert result.exit_code == 0, result.output
    json.loads(result.stdout)
    text = log.read_text()
    assert text.startswith("earlier run\n")  # appended, not replaced
    assert "ANSIBLE-PRINT-NOISE" in text and "ANSIBLE-CHILD-NOISE" in text
    assert "fleet commit" in text
    assert "NOISE" not in result.stdout and "NOISE" not in result.stderr


# ── bay plan --remote: the box prediction becomes steps ─────────────────────


def _box_report(*containers: tuple[str, str, list[str]]) -> list[dict[str, Any]]:
    """What default_box_check returns: one plan-only report per box."""
    return [
        {
            "box": "box-1",
            "error": None,
            "report": {
                "ok": True,
                "plan_only": True,
                "containers": [
                    {"name": n, "action": a, "reasons": r} for n, a, r in containers
                ],
            },
        }
    ]


_MEMORY = "memory: memswap_limit 1g -> 512m"


def _remote(world: dict[str, Path], entries: list[dict[str, Any]] | None) -> dict[str, Any]:
    calls: list[Path] = []

    def check(cx: Context, box_env: str, services_file: Path) -> list[dict[str, Any]] | None:
        calls.append(services_file)
        return entries

    plan = planmod.make_plan(
        project(world), planmod.PlanOptions(box_check=True), check_box=check
    )
    assert len(calls) == 1
    return plan


def test_box_predicts_recreates_the_compile_diff_misses(
    world: dict[str, Path], box: FakeBox
) -> None:
    do_up(world)
    assert [s for s in make(world)["steps"]] == []  # the compile diff is empty
    plan = _remote(
        world,
        _box_report(
            ("webapp", "recreate", ["config_hash: changed (aaa -> bbb)", _MEMORY]),
            ("postgres", "recreate", ["config_hash: changed (ccc -> ddd)", _MEMORY]),
            ("traefik", "noop", []),
        ),
    )
    jsonschema.validate(plan, PLAN_SCHEMA)
    assert plan["box_checked"] is True
    steps = plan["steps"]
    assert [(s["id"], s["container"], s["action"], s["source"], s["risk"]) for s in steps] == [
        ("s1", "postgres", "recreate", "box", "safe"),
        ("s2", "webapp", "recreate", "box", "safe"),
    ]
    assert steps[0]["project"] is None and steps[1]["project"] == "webapp"
    assert "memory:" in steps[1]["reason"] and "box box-1 predicts recreate" in steps[1]["reason"]
    assert plan["verdict"] == "auto"
    assert plan["box_prediction"]["checked"] is True
    assert {c["name"] for c in plan["box_prediction"]["containers"]} == {
        "webapp",
        "postgres",
        "traefik",
    }
    text = planmod.render(plan)
    assert "box prediction: 1 noop, 2 recreate" in text
    assert not BANNED.search(text), BANNED.search(text)


def test_box_remove_is_destructive(world: dict[str, Path], box: FakeBox) -> None:
    do_up(world)
    plan = _remote(world, _box_report(("old-thing", "remove", ["orphan: gone from the list"])))
    assert [(s["action"], s["risk"], s["source"]) for s in plan["steps"]] == [
        ("remove", "destructive", "box")
    ]
    assert plan["verdict"] == "approve"


def test_box_prediction_explained_by_the_compile_diff_adds_no_step(
    world: dict[str, Path], box: FakeBox
) -> None:
    do_up(world)
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    plan = _remote(world, _box_report(("webapp", "recreate", ["env: values differ for X"])))
    assert [(s["container"], s["source"]) for s in plan["steps"]] == [("webapp", "compile")]


def test_box_check_without_a_prediction_blocks(world: dict[str, Path], box: FakeBox) -> None:
    do_up(world)
    plan = _remote(world, [])
    assert plan["verdict"] == "blocked"
    assert any("gave no prediction" in b for b in plan["blockers"])
    old = _remote(world, [{"box": "box-1", "error": None, "report": {"ok": True}}])
    assert any("older Bay" in b for b in old["blockers"])


def test_without_remote_the_prediction_is_empty(world: dict[str, Path], box: FakeBox) -> None:
    plan = make(world)
    assert plan["box_prediction"] == {"checked": False, "containers": [], "errors": []}
    assert {s["source"] for s in plan["steps"]} == {"compile"}


def test_default_box_check_reads_the_per_box_files(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bay_cli.commands import ops

    seen: list[list[str]] = []

    def fake_run(cx: Context, playbook: str, env: str, tags: Any, extra: list[str]) -> None:
        seen.append(extra)
        assert "--check" in extra and "bay_reconciler_plan_only=true" in extra
        report_dir = next(
            json.loads(a)["bay_reconciler_plan_report_dir"]
            for a in extra
            if a.startswith("{") and "bay_reconciler_plan_report_dir" in a
        )
        report = {"ok": True, "containers": [{"name": "webapp", "action": "noop", "reasons": []}]}
        (Path(report_dir) / "box-1.json").write_text(json.dumps(report))
        (Path(report_dir) / "box-2.json").write_text("{not json")

    monkeypatch.setattr(ops, "_run_playbook", fake_run)
    entries = planmod.default_box_check(cx_of(world), "production", world["fleet"] / "x.yml")
    assert seen
    assert entries is not None
    assert [(e["box"], e["error"] is None) for e in entries] == [("box-1", True), ("box-2", False)]
    assert entries[0]["report"]["containers"][0]["name"] == "webapp"


# ── bay up pushes only a fleet that is its own repo ─────────────────────────


def test_fleet_root_is_toplevel_is_pushed(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    from bay_cli import gitrepo

    _with_remote(world, tmp_path)
    assert gitrepo.is_toplevel(world["fleet"])
    doc = json.loads(cli(world, "up", "--json").stdout)
    assert doc["pushed"] is True and doc["push_skipped"] is None


def test_fleet_inside_a_larger_repo_is_committed_not_pushed(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    import shutil

    from bay_cli import gitrepo

    outer = tmp_path / "workspace"
    outer.mkdir()
    fleet = outer / "fleet"
    shutil.move(str(world["fleet"]), str(fleet))
    shutil.rmtree(fleet / ".git")
    (outer / "README").write_text("other work\n")
    git(outer, "init", "-q")
    commit_all(outer, "workspace")
    remote = tmp_path / "workspace-remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(outer, "remote", "add", "origin", str(remote))
    git(outer, "push", "-q", "-u", "origin", "main")
    before = git(remote, "rev-parse", "main")
    moved = {**world, "fleet": fleet}
    assert not gitrepo.is_toplevel(fleet)

    result = cli(moved, "up", "--json")
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    assert doc["pushed"] is False and doc["push_error"] is None
    assert "inside a larger repo" in doc["push_skipped"]
    assert "inside a larger repo" in result.stderr
    assert git(outer, "rev-parse", "HEAD") == doc["receipt_commit"]  # committed
    assert git(remote, "rev-parse", "main") == before  # not pushed


# ── --log takes the deploy child's stderr too ───────────────────────────────

_CHILD = (
    "import sys; sys.stderr.write('CHILD-STDERR-LINE\\n'); "
    "sys.stdout.write('CHILD-STDOUT-LINE\\n')"
)


def test_log_file_takes_the_child_stderr(
    world: dict[str, Path], tmp_path: Path, box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bay_cli import runner as runmod

    def deploy(cx: Context, box_env: str, **kw: Any) -> None:
        # The real path: ansible.run_playbook -> runner.run(capture=False),
        # which hands sys.stdout and sys.stderr to the child.
        runmod.run([sys.executable, "-c", _CHILD], capture=False)
        box.deploy(cx, box_env, **kw)

    monkeypatch.setattr(applymod, "default_deploy", deploy)
    log = tmp_path / "up.log"
    for args in (("up", "--log", str(log)), ("up", "--json", "--log", str(log))):
        result = cli(world, *args)
        assert result.exit_code == 0, result.output
        assert "CHILD" not in result.stdout and "CHILD" not in result.stderr, args
    text = log.read_text()
    assert text.count("CHILD-STDERR-LINE") == 2 and text.count("CHILD-STDOUT-LINE") == 2


def test_log_file_takes_an_inheriting_child(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    from bay_cli.commands.project_cmd import routed_output

    log = tmp_path / "x.log"
    with routed_output(False, log) as say:
        say("progress")
        subprocess.run([sys.executable, "-c", _CHILD], check=True)  # inherits fd 1 and 2
    print("after-stdout")
    print("after-stderr", file=sys.stderr)
    out, err = capfd.readouterr()
    text = log.read_text()
    assert "progress" in text and "CHILD-STDERR-LINE" in text and "CHILD-STDOUT-LINE" in text
    assert "CHILD" not in out + err
    assert "after-stdout" in out and "after-stderr" in err  # both descriptors restored


# ── plan fidelity: the check-mode plan hashes the env files a deploy writes ──

_DEPLOY_STACK = ROOT / "roles" / "deploy_stack" / "tasks"
_RECONCILE_YML = ROOT / "roles" / "container_lifecycle" / "tasks" / "reconcile.yml"
#: The reconcile.yml tasks that read the env files and build the bundle entries.
_ENTRY_TASKS = (
    "Reset the reconcile bundle entries",
    "Read the rendered env files in one pass",
    "Fail with the list of env files that could not be read",
    "Build reconcile bundle entries",
)
#: Live render in deploy_stack/tasks/main.yml -> its scratch twin in env_scratch.yml.
_MIRRORS = {
    "Generate service env files": "Render the service env files into the scratch directory",
    "Generate accessory env files": "Render the accessory env files into the scratch directory",
    "Generate webhook receiver env file": (
        "Render the webhook receiver env file into the scratch directory"
    ),
    "Generate watchtower env file": "Render the watchtower env file into the scratch directory",
}


def _flat(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for task in tasks:
        out.append(task)
        for key in ("block", "rescue", "always"):
            out.extend(_flat(task.get(key) or []))
    return out


def _named(path: Path) -> dict[str, dict[str, Any]]:
    return {t["name"]: t for t in _flat(yaml.safe_load(path.read_text())) if "name" in t}


def test_the_scratch_renders_mirror_the_live_ones_and_never_write_live() -> None:
    live = _named(_DEPLOY_STACK / "main.yml")
    scratch = _named(_DEPLOY_STACK / "env_scratch.yml")
    for live_name, scratch_name in _MIRRORS.items():
        a, b = live[live_name], scratch[scratch_name]
        for key in ("loop", "when", "vars", "loop_control"):
            assert a.get(key) == b.get(key), f"{scratch_name}: {key} drifted from {live_name}"
        ta, tb = a["ansible.builtin.template"], b["ansible.builtin.template"]
        assert ta["src"] == tb["src"]
        assert ta["dest"].startswith("{{ stack_dir }}/env/")
        assert tb["dest"].startswith("{{ _deploy_stack_env_scratch.path }}/env/")
        assert ta["dest"].removeprefix("{{ stack_dir }}") == tb["dest"].removeprefix(
            "{{ _deploy_stack_env_scratch.path }}"
        )
        assert b["check_mode"] is False and b["no_log"] is True and b["diff"] is False
    for task in scratch.values():
        assert task["check_mode"] is False, task["name"]
        assert "stack_dir" not in json.dumps(task), f"{task['name']} names a live path"
    include = live["Render the env files into a scratch directory for the check-mode plan"]
    assert include["when"] == "ansible_check_mode"
    assert include["ansible.builtin.include_tasks"] == "env_scratch.yml"
    cleanup = live["Remove the check-mode env scratch directory"]
    assert cleanup["check_mode"] is False
    assert cleanup["ansible.builtin.file"] == {
        "path": "{{ _deploy_stack_env_scratch.path }}",
        "state": "absent",
    }
    main = yaml.safe_load((_DEPLOY_STACK / "main.yml").read_text())
    stack = next(t for t in main if t.get("name") == "Deploy stack")
    assert cleanup in stack["always"], "the scratch secrets must go on every path"


_LIVE_ENV = "# Ansible managed\n# Environment file for webapp\nLOG_LEVEL=info\nAPP_MODE=web\n"


def _run_check_mode_entries(tmp_path: Path) -> dict[str, Any]:
    """Run the real scratch render and the real entry build with --check on localhost.

    The fake box: ``stack/env/webapp.env`` holds the same two variables as the
    compiled service, in the other order. Returns what the run saw.
    """
    stack = tmp_path / "stack"
    (stack / "env").mkdir(parents=True)
    live = stack / "env" / "webapp.env"
    live.write_text(_LIVE_ENV)
    os.utime(live, (1_000_000_000, 1_000_000_000))
    out = tmp_path / "out"
    out.mkdir()
    spec = {
        "name": "webapp",
        "image": "ghcr.io/acme/webapp:1",
        "type": "service",
        "env_file": str(live),
        "labels": {},
    }
    extra = {
        "stack_dir": str(stack),
        "active_services": {"webapp": {"env": {"clear": {"APP_MODE": "web", "LOG_LEVEL": "info"}}}},
        "active_accessories": {},
        "secrets": {},
        "webhook": {},
        "_reconcile_specs": [spec],
        "out_dir": str(out),
    }
    run = tmp_path / "run"
    run.mkdir()
    (run / "vars.json").write_text(json.dumps(extra))
    (run / "ansible.cfg").write_text("[defaults]\n")
    entries = [_named(_RECONCILE_YML)[n] for n in _ENTRY_TASKS]
    (run / "entries.yml").write_text(yaml.safe_dump(entries, sort_keys=False))
    (run / "play.yml").write_text(
        yaml.safe_dump(
            [
                {
                    "hosts": "localhost",
                    "connection": "local",
                    "gather_facts": False,
                    "tasks": [
                        {
                            "name": "Render the env files into a scratch directory",
                            "ansible.builtin.include_role": {
                                "name": "deploy_stack",
                                "tasks_from": "env_scratch",
                            },
                        },
                        {
                            "name": "Build the entries",
                            "ansible.builtin.include_tasks": str(run / "entries.yml"),
                        },
                        {
                            "name": "Save the entries",
                            "ansible.builtin.copy": {
                                "content": "{{ _reconcile_entries | to_json }}",
                                "dest": "{{ out_dir }}/entries.json",
                            },
                            "check_mode": False,
                        },
                        {
                            "name": "Save the scratch file and its directory name",
                            "ansible.builtin.copy": {
                                "src": "{{ _deploy_stack_env_scratch.path }}/env/webapp.env",
                                "remote_src": True,
                                "dest": "{{ out_dir }}/scratch-webapp.env",
                            },
                            "check_mode": False,
                        },
                        {
                            "name": "Save the scratch directory name",
                            "ansible.builtin.copy": {
                                "content": "{{ _deploy_stack_env_scratch.path }}",
                                "dest": "{{ out_dir }}/scratch-path",
                            },
                            "check_mode": False,
                        },
                        # deploy_stack/tasks/main.yml, always:
                        _named(_DEPLOY_STACK / "main.yml")[
                            "Remove the check-mode env scratch directory"
                        ],
                    ],
                }
            ],
            sort_keys=False,
        )
    )
    env = {
        **os.environ,
        "ANSIBLE_ROLES_PATH": str(ROOT / "roles"),
        "ANSIBLE_FILTER_PLUGINS": str(ROOT / "filter_plugins"),
        "ANSIBLE_CONFIG": str(run / "ansible.cfg"),
        "ANSIBLE_NOCOLOR": "1",
        "ANSIBLE_LOCALHOST_WARNING": "0",
        "ANSIBLE_INVENTORY_UNPARSED_WARNING": "0",
    }
    proc = subprocess.run(
        [
            sys.executable, "-m", "ansible.cli.playbook",
            "-i", "localhost,",
            "--check",
            "-e", f"@{run / 'vars.json'}",
            str(run / "play.yml"),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]
    return {
        "spec": spec,
        "live": live,
        "stack": stack,
        "entries": json.loads((out / "entries.json").read_text()),
        "scratch_bytes": (out / "scratch-webapp.env").read_bytes(),
        "scratch_path": Path((out / "scratch-path").read_text()),
    }


def test_check_mode_plan_sees_an_env_file_that_only_changed_order(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    sys.path.insert(0, str(ROOT / "filter_plugins"))
    from bay_filters import bay_spec_hash

    from bay_reconcile import ContainerState, load_bundle
    from bay_reconcile.__main__ import reconcile

    seen = _run_check_mode_entries(tmp_path)
    live: Path = seen["live"]

    # Check mode changed nothing live, and the scratch secrets are gone.
    assert live.read_text() == _LIVE_ENV and live.stat().st_mtime == 1_000_000_000
    assert sorted(p.relative_to(seen["stack"]).as_posix() for p in seen["stack"].rglob("*")) == [
        "env",
        "env/webapp.env",
    ]
    assert not seen["scratch_path"].exists()

    # The fake box: same variables, other order.
    new = seen["scratch_bytes"]
    old = live.read_bytes()
    assert new != old
    assert sorted(new.decode().splitlines()) == sorted(old.decode().splitlines())

    (entry,) = seen["entries"]
    assert entry["env_file_change"] == {
        "live": True,
        "added": [],
        "removed": [],
        "changed": [],
        "reordered": True,
    }
    old_hash = bay_spec_hash(seen["spec"], env_digest=hashlib.sha256(old).hexdigest())
    new_hash = bay_spec_hash(seen["spec"], env_digest=hashlib.sha256(new).hexdigest())
    assert entry["config_hash"] == new_hash != old_hash

    # The box runs the container the last deploy made, from the live file.
    class Box:
        def observe(self, managed_label: str) -> dict[str, ContainerState]:
            return {
                "webapp": ContainerState(
                    name="webapp",
                    exists=True,
                    image=entry["image"],
                    config_hash=old_hash,
                    status="running",
                    managed=True,
                    env={"APP_MODE": "web", "LOG_LEVEL": "info"},
                    labels={},
                    volumes=(),
                )
            }

    code, report = reconcile(load_bundle({"containers": [entry]}), Box(), plan_only=True)  # type: ignore[arg-type]
    assert code == 0
    (predicted,) = report["containers"]  # type: ignore[misc]
    assert predicted["action"] == "recreate"
    assert "env_file: the env file bytes differ (same variables, different order)" in (
        predicted["reasons"]
    )

    # bay plan --remote turns it into a step.
    do_up(world)
    plan = _remote(world, [{"box": "box-1", "error": None, "report": report}])
    (step,) = plan["steps"]
    assert (step["container"], step["action"], step["source"]) == ("webapp", "recreate", "box")
    assert "same variables, different order" in step["reason"]
    assert step["reason"].startswith("box box-1 predicts recreate: config_hash: changed")


# ── report directories live outside every working tree ──────────────────────

#: The real one: the ``box`` fixture swaps ``applymod.default_deploy`` for a fake.
_REAL_DEFAULT_DEPLOY = applymod.default_deploy


def _json_var(extra: list[str], key: str) -> Path:
    return Path(next(json.loads(a)[key] for a in extra if a.startswith("{") and key in a))


def test_box_check_reports_go_to_a_temp_dir_never_cwd(
    world: dict[str, Path], tmp_path: Path, box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bay_cli.commands import ops

    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    seen: dict[str, Path] = {}

    def fake_run(cx: Context, playbook: str, env: str, tags: Any, extra: list[str]) -> None:
        seen["plan"] = _json_var(extra, "bay_reconciler_plan_report_dir")
        seen["real"] = _json_var(extra, "bay_reconciler_report_dir")
        for d in seen.values():
            assert d.is_dir()
        report = {"ok": True, "containers": [{"name": "webapp", "action": "noop", "reasons": []}]}
        (seen["plan"] / "box-1.json").write_text(json.dumps(report))

    monkeypatch.setattr(ops, "_run_playbook", fake_run)
    cx = cx_of(world)
    entries = planmod.default_box_check(cx, "production", world["fleet"] / "x.yml")
    assert entries and entries[0]["report"]["containers"][0]["name"] == "webapp"
    for d in seen.values():
        assert not d.exists(), f"{d} was not cleaned up"
        assert not d.resolve().is_relative_to(cwd.resolve())
        assert not d.resolve().is_relative_to(cx.framework_root.resolve())
    assert list(cwd.iterdir()) == []


def test_up_deploy_reports_go_to_a_temp_dir_never_cwd(
    world: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from bay_cli.commands import ops, validate

    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    seen: dict[str, Any] = {}

    def fake_run(cx: Context, playbook: str, env: str, tags: Any, extra: list[str]) -> None:
        seen["dir"] = _json_var(extra, "bay_reconciler_report_dir")
        (seen["dir"] / "box-1.json").write_text(json.dumps({"results": []}))

    def fake_health(env: str, root: Path, bay_dir: Path, *, report_dir: Path | None) -> None:
        seen["read"] = report_dir
        seen["files"] = sorted(p.name for p in report_dir.iterdir()) if report_dir else None

    monkeypatch.setattr(
        validate, "run_validation", lambda *a, **k: SimpleNamespace(total_issues=0)
    )
    monkeypatch.setattr(ops, "_run_playbook", fake_run)
    monkeypatch.setattr(ops, "_invalidate_rig_cache", lambda *_: None)
    monkeypatch.setattr(ops, "_run_post_deploy_healthcheck", fake_health)
    cx = cx_of(world)
    _REAL_DEFAULT_DEPLOY(cx, "production")

    assert seen["read"] == seen["dir"] and seen["files"] == ["box-1.json"]
    assert not seen["dir"].exists()
    assert not seen["dir"].resolve().is_relative_to(cwd.resolve())
    assert not seen["dir"].resolve().is_relative_to(cx.framework_root.resolve())
    assert list(cwd.iterdir()) == []


def test_up_and_plan_run_the_same_deploy_tag(
    world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plan and up do the same container work: both run ``deploy_stack``.

rebuild.sh is rendered under that tag by the git_deploy role (see
tests/test_git_deploy_rebuild_render.py), so up needs no ``git_deploy`` tag,
which would also clone, build and pull. Up adds ``backup`` (2.23.2): the
backup role installs scripts and timers and predicts no container, so the
plan's check-mode run leaves it out.
"""
    from types import SimpleNamespace

    from bay_cli.commands import ops, validate

    seen: dict[str, Any] = {}

    def fake_run(cx: Context, playbook: str, env: str, tags: Any, extra: list[str]) -> None:
        seen["tags"] = tags
        seen["playbook"] = playbook

    monkeypatch.setattr(
        validate, "run_validation", lambda *a, **k: SimpleNamespace(total_issues=0)
    )
    monkeypatch.setattr(ops, "_run_playbook", fake_run)
    monkeypatch.setattr(ops, "_invalidate_rig_cache", lambda *_: None)
    monkeypatch.setattr(ops, "_run_post_deploy_healthcheck", lambda *a, **k: None)
    _REAL_DEFAULT_DEPLOY(cx_of(world), "production")

    assert seen["playbook"] == "deploy"
    assert seen["tags"] == "deploy_stack,backup" == applymod.UP_DEPLOY_TAGS

    plan_tags: list[Any] = []

    def fake_plan_run(cx: Context, playbook: str, env: str, tags: Any, extra: list[str]) -> None:
        plan_tags.append(tags)

    monkeypatch.setattr(ops, "_run_playbook", fake_plan_run)
    planmod.default_box_check(cx_of(world), "production", world["fleet"] / "x.yml")
    assert plan_tags == ["deploy_stack"]
    assert seen["tags"].split(",") == [*plan_tags, "backup"]


def test_the_report_hand_off_honours_the_report_dir_var() -> None:
    tasks = _named(_RECONCILE_YML)
    for name in (
        "Ensure the control-node report directory exists",
        "Hand the reconciler report to the CLI",
    ):
        assert "bay_reconciler_report_dir | default(" in json.dumps(tasks[name]), name
    assert ".reconcile-report/" in (ROOT / ".gitignore").read_text().splitlines()


# ── bay up pins every project it deployed ───────────────────────────────────


def _three_in_fleet(world: dict[str, Path]) -> dict[str, str]:
    """Three projects in the fleet, compiled and committed, none pinned yet.

    The state right after a cutover: the services file holds all three, no
    lock pins a commit. Returns ``{name: last fleet commit of projects/<name>/}``.
    """
    for name in ("alpha", "beta", "status"):
        path = world["fleet"] / "projects" / name / "bay.toml"
        path.parent.mkdir()
        path.write_text(STATUS_TOML.replace("status", name))
        commit_all(world["fleet"], f"add {name}")
    with planmod.compiled_fleet(cx_of(world)) as comp:
        assert comp.result is not None, comp.errors
        (world["fleet"] / GENERATED_SERVICES).write_text(comp.result.text())
    commit_all(world["fleet"], "compile")
    return {
        n: git(world["fleet"], "log", "-1", "--format=%H", "--", f"projects/{n}")
        for n in ("alpha", "beta", "status")
    }


def test_up_pins_every_in_fleet_project_it_deployed(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    commits = _three_in_fleet(world)
    anywhere = tmp_path / "anywhere"
    anywhere.mkdir()

    up = cli(world, "up", "--json", "--project", "status", cwd=anywhere)
    assert up.exit_code == 0, up.output
    doc = json.loads(up.stdout)
    assert box.deploys == ["production"]
    assert sorted((r["project"], r["env"], r["commit"]) for r in doc["pinned"]) == [
        (n, "production", commits[n]) for n in ("alpha", "beta", "status")
    ]
    assert any(n.startswith("webapp has no pinned commit") for n in doc["notes"])
    assert git(world["fleet"], "log", "-1", "--format=%s") == "bay: receipt production (3 projects)"
    assert git(world["fleet"], "status", "--porcelain") == ""

    for name in ("alpha", "beta", "status"):
        raw = lockfile.read(lockfile.lock_path(world["fleet"], name))
        assert raw is not None, name
        record = raw["envs"]["production"]
        assert raw["commit"] == record["commit"] == commits[name]
        assert record["result"] == "ok" and record["plan_id"] == doc["plan_id"]
        assert record["deployed_at"] and record["last_receipt_sha256"]
        assert "previous" not in record  # no earlier pin
        shown = json.loads(cli(world, "show", name, "--json", cwd=anywhere).stdout)
        assert shown["envs"][0]["status"] == "ok", (name, shown["envs"][0]["reason"])

    # the unpinned repo project stays unpinned
    assert lock_of(world)["commit"] is None and lock_of(world)["envs"] == {}

    # Once pinned, a project in the fleet moves only with its own bay up: a
    # deploy through beta reads alpha at its pin, and alpha keeps it.
    path = world["fleet"] / "projects" / "alpha" / "bay.toml"
    path.write_text(path.read_text().replace('MODE = "one"', 'MODE = "two"'))
    second = commit_all(world["fleet"], "alpha two")
    assert cli(world, "up", "--json", "--project", "beta", cwd=anywhere).exit_code == 0
    raw = lockfile.read(lockfile.lock_path(world["fleet"], "alpha"))
    assert raw is not None and raw["commit"] == commits["alpha"]
    shown = json.loads(cli(world, "show", "alpha", "--json", cwd=anywhere).stdout)
    assert shown["envs"][0]["status"] == "behind"

    assert cli(world, "up", "--json", "--project", "alpha", cwd=anywhere).exit_code == 0
    raw = lockfile.read(lockfile.lock_path(world["fleet"], "alpha"))
    assert raw is not None
    assert raw["commit"] == raw["envs"]["production"]["commit"] == second
    assert raw["envs"]["production"]["previous"]["commit"] == commits["alpha"]
    for name in ("alpha", "beta", "status"):
        shown = json.loads(cli(world, "show", name, "--json", cwd=anywhere).stdout)
        assert shown["envs"][0]["status"] == "ok", (name, shown["envs"][0]["reason"])


def test_a_failed_deploy_marks_every_deployed_project_half(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    _three_in_fleet(world)
    anywhere = tmp_path / "anywhere"
    anywhere.mkdir()
    box.fail = True
    assert cli(world, "up", "--json", "--project", "status", cwd=anywhere).exit_code == 1
    for name in ("alpha", "beta", "status"):
        raw = lockfile.read(lockfile.lock_path(world["fleet"], name))
        assert raw is not None and raw["envs"]["production"]["result"] == "failed"
        shown = json.loads(cli(world, "show", name, "--json", cwd=anywhere).stdout)
        assert shown["envs"][0]["status"] == "HALF"


def test_a_pinned_repo_project_keeps_its_commit(world: dict[str, Path], box: FakeBox) -> None:
    pinned = git(world["app"], "rev-parse", "HEAD")
    do_up(world)
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')  # committed, not pinned
    _three_in_fleet(world)
    up = applymod.up(planmod.load_project(cx_of(world), "status"), planmod.PlanOptions())
    assert up["result"] == "ok"
    raw = lock_of(world)
    assert raw["commit"] == raw["envs"]["production"]["commit"] == pinned
    assert raw["envs"]["production"]["plan_id"] == up["plan_id"]
    assert ("webapp", "production", pinned) in {
        (r["project"], r["env"], r["commit"]) for r in up["pinned"]
    }


# ── 2.1: lock v2, the repo source, one folder per project ───────────────────


def _repo_project(
    world: dict[str, Path],
    tmp_path: Path,
    name: str,
    files: dict[str, str],
    *,
    toml_path: str = "bay.toml",
    remote_name: str | None = None,
    pin: bool = True,
) -> tuple[Path, str]:
    """A repo project: a bare remote with ``files`` pushed, and its lock in the fleet.

    Returns the remote and the pushed commit. Two calls with one
    ``remote_name`` add a second project to the same repo.
    """
    remote = tmp_path / "remotes" / f"{remote_name or name}.git"
    work = tmp_path / "work" / (remote_name or name)
    if not remote.exists():
        git(tmp_path, "init", "-q", "--bare", str(remote))
        git(tmp_path, "clone", "-q", str(remote), str(work))
    for rel, text in files.items():
        (work / rel).parent.mkdir(parents=True, exist_ok=True)
        (work / rel).write_text(text)
    commit = commit_all(work, f"add {name}")
    git(work, "push", "-q", "origin", "HEAD:main")
    raw = lockfile.new_lock(name, repo=str(remote), toml_path=toml_path)
    if pin:
        raw["commit"] = commit
    lockfile.write(lockfile.lock_path(world["fleet"], name), raw)
    commit_all(world["fleet"], f"bay: init {name}")
    return remote, commit


def _toml(name: str, extra: str = "") -> str:
    return (
        f'name = "{name}"\nfleet = "testfleet"\nimage = "ghcr.io/acme/{name}:1"\nport = 80\n'
        f'health = "none"\n{extra}\n[access]\nmode = "public"\n\n'
        f'[deploy.production]\ndomain = "{name}.example.com"\n'
    )


def test_lock_v2_has_no_local_path(world: dict[str, Path], box: FakeBox) -> None:
    raw = lockfile.new_lock("demo", repo="git@example.com:acme/demo.git")
    assert set(raw) == {"lock_version", "name", "repo", "toml_path", "commit", "envs"}
    assert raw["lock_version"] == 2
    lockfile.write(lockfile.lock_path(world["fleet"], "demo"), raw)
    assert lockfile.lock_path(world["fleet"], "demo") == world["fleet"] / "projects/demo/bay.lock"
    # The schema has no local_path any more: a lock that carries one is refused.
    with pytest.raises(lockfile.LockWriteError, match="local_path"):
        lockfile.write(lockfile.lock_path(world["fleet"], "demo"), {**raw, "local_path": "/x"})
    commit_all(world["fleet"], "a demo lock")
    do_up(world)
    assert "local_path" not in lock_of(world) and lock_of(world)["lock_version"] == 2


def test_lock_v1_migrates_to_v2(world: dict[str, Path], box: FakeBox) -> None:
    path = lockfile.lock_path(world["fleet"], "webapp")
    v1 = {**json.loads(path.read_text()), "lock_version": 1, "local_path": None}
    path.write_text(json.dumps(v1, indent=2) + "\n")
    commit_all(world["fleet"], "a v1 lock")
    raw = lockfile.read(path)
    assert raw is not None and raw["lock_version"] == 2 and "local_path" not in raw
    from bay_cli.fleet import load_lock

    assert load_lock(path, world["fleet"]).name == "webapp"
    # The next write (bay up) stores version 2.
    do_up(world)
    stored = json.loads(path.read_text())
    assert stored["lock_version"] == 2 and "local_path" not in stored


def test_repo_source_prefers_matching_origin_checkout(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    proj = project(world)
    assert proj.source == "checkout" and proj.checkout == world["app"]
    # WANTED is the checkout's HEAD, even before the push.
    local = edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "warn"', push=False)
    assert make(world)["wanted"]["commit"] == local
    # A checkout of another repo is not used: the cache is.
    stranger = tmp_path / "stranger"
    git(tmp_path, "init", "-q", str(stranger))
    git(stranger, "remote", "add", "origin", "git@example.com:acme/stranger.git")
    other = project(world, cwd=stranger)
    assert other.source == "cache"


def test_repo_source_falls_back_to_bare_cache(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    from bay_cli import gitrepo, reposource

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    proj = project(world, cwd=elsewhere)
    expected = world["fleet"] / ".bay-cache" / "repos" / reposource.cache_slug(str(world["remote"]))
    assert proj.source == "cache" and proj.checkout == expected
    assert gitrepo.is_bare(expected)
    # The cache never shows in the fleet's git status.
    assert git(world["fleet"], "status", "--porcelain") == ""
    # It is fetched before each plan: a commit pushed after the clone is WANTED.
    pushed = edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "warn"')
    plan = planmod.make_plan(project(world, cwd=elsewhere), planmod.PlanOptions())
    assert plan["wanted"]["commit"] == pushed
    assert plan["blockers"] == []


def test_cache_wanted_follows_the_deploy_branch(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    """S7: a mirror cache's HEAD is the remote default branch; WANTED is the deploy branch."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    # No branch declared: WANTED is the mirror's HEAD (main).
    main_head = git(world["remote"], "rev-parse", "main")
    plan = planmod.make_plan(project(world, cwd=elsewhere), planmod.PlanOptions())
    assert plan["wanted"]["commit"] == main_head

    declared = edit_app(
        world, "[deploy.production]\n", '[deploy.production]\nbranch = "develop"\n'
    )
    git(world["app"], "checkout", "-q", "-b", "develop")
    develop = edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "warn"', push=False)
    git(world["app"], "push", "-q", "origin", "develop")
    git(world["app"], "checkout", "-q", "main")
    assert git(world["remote"], "rev-parse", "main") == declared

    proj = project(world, cwd=elsewhere)
    assert proj.source == "cache"
    plan = planmod.make_plan(proj, planmod.PlanOptions())
    assert plan["wanted"]["commit"] == develop, "refs/heads/develop, not the mirror HEAD"
    assert planmod.read_wanted(proj, None).commit == develop, "one branch for every env"
    # The checkout you stand in keeps its own HEAD.
    assert make(world)["wanted"]["commit"] == declared


def test_two_projects_one_repo_share_one_cache(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    _repo_project(
        world, tmp_path, "alpha", {"apps/alpha/bay.toml": _toml("alpha")},
        toml_path="apps/alpha/bay.toml", remote_name="mono",
    )
    _repo_project(
        world, tmp_path, "beta", {"apps/beta/bay.toml": _toml("beta")},
        toml_path="apps/beta/bay.toml", remote_name="mono",
    )
    with planmod.compiled_fleet(cx_of(world)) as comp:
        assert comp.result is not None, comp.errors
        assert {"alpha", "beta"} <= set(comp.result.services)
    from bay_cli import reposource

    # webapp pins no commit yet, so only alpha and beta were read: one cache.
    caches = sorted(p.name for p in (world["fleet"] / ".bay-cache" / "repos").iterdir())
    mono = str(tmp_path / "remotes" / "mono.git")
    assert caches == [reposource.cache_slug(mono)]
    assert reposource.cache_path(world["fleet"], mono).name == caches[0]


def test_plan_missing_commit_is_an_error_not_a_skip(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    _repo_project(world, tmp_path, "ghost", {"bay.toml": _toml("ghost")})
    path = lockfile.lock_path(world["fleet"], "ghost")
    raw = json.loads(path.read_text())
    raw["commit"] = "0123456789ab"  # in neither the checkout nor the cache
    path.write_text(json.dumps(raw, indent=2) + "\n")
    commit_all(world["fleet"], "pin a commit nobody pushed")
    plan = make(world)
    assert plan["verdict"] == "blocked"
    assert any(
        b.startswith("ghost: commit 0123456789ab is in neither") and "push it" in b
        for b in plan["blockers"]
    ), plan["blockers"]
    result = runner.invoke(app, ["compile", "--fleet", str(world["fleet"]), "--check"])
    assert result.exit_code != 0 and "ghost: commit 0123456789ab" in result.output


def test_up_refuses_commit_not_on_remote(world: dict[str, Path], box: FakeBox) -> None:
    do_up(world)
    before = lockfile.lock_path(world["fleet"], "webapp").read_text()
    local = edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "warn"', push=False)
    plan = make(world)
    assert plan["wanted"]["commit"] == local
    assert any("push first" in n for n in plan["notes"])  # plan warns
    with pytest.raises(applymod.Refused, match="push first"):
        do_up(world)  # up refuses
    assert lockfile.lock_path(world["fleet"], "webapp").read_text() == before
    git(world["app"], "push", "-q", "origin", "main")
    assert do_up(world)["commit"] == local


def test_init_toml_path_monorepo(world: dict[str, Path], tmp_path: Path, box: FakeBox) -> None:
    repo = tmp_path / "mono"
    git(tmp_path, "init", "-q", str(repo))
    git(repo, "remote", "add", "origin", "git@example.com:acme/mono.git")
    (repo / "services" / "api").mkdir(parents=True)
    (repo / "Dockerfile").write_text("FROM x\nEXPOSE 7000\n")
    commit_all(repo, "mono")
    result = cli(
        world, "init", "--name", "api", "--toml-path", "services/api/bay.toml", "--json", cwd=repo
    )
    assert result.exit_code == 0, result.output
    assert (repo / "services" / "api" / "bay.toml").is_file()
    assert not (repo / "bay.toml").exists()
    raw = lockfile.read(lockfile.lock_path(world["fleet"], "api"))
    assert raw is not None and raw["toml_path"] == "services/api/bay.toml"
    assert raw["repo"] == "git@example.com:acme/mono.git"
    assert "port = 7000" in (repo / "services" / "api" / "bay.toml").read_text()
    bad = cli(world, "init", "--name", "bad", "--toml-path", "../x/bay.toml", cwd=repo)
    assert bad.exit_code != 0


def test_init_toml_path_finds_root_dockerfile(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    """The Dockerfile sits at the repo root, the default build context, not beside the toml."""
    repo = tmp_path / "mono"
    git(tmp_path, "init", "-q", str(repo))
    git(repo, "remote", "add", "origin", "git@example.com:acme/mono.git")
    (repo / "services" / "api").mkdir(parents=True)
    (repo / "Dockerfile").write_text("FROM x\nEXPOSE 7000\n")
    commit_all(repo, "mono")
    result = cli(
        world, "init", "--name", "api", "--toml-path", "services/api/bay.toml", "--json", cwd=repo
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["warnings"] == []
    text = (repo / "services" / "api" / "bay.toml").read_text()
    assert "No Dockerfile found" not in text and "port = 7000" in text


def test_init_refuses_in_fleet_folder(world: dict[str, Path], box: FakeBox) -> None:
    """bay init in a fleet folder (or below it) stops before it writes anything."""
    fleet = world["fleet"]
    before = git(fleet, "rev-parse", "HEAD")
    for where in (fleet, fleet / "projects"):
        result = cli(world, "init", "--name", "inside", cwd=where)
        assert result.exit_code != 0
        assert f"this is a fleet folder ({fleet}); bay init drafts a bay.toml in an app repo" in str(
            result.exception
        )
        assert "projects/<name>/bay.toml" in (result.exception.hint or "")
    assert not (fleet / "bay.toml").exists() and not (fleet / "projects" / "bay.toml").exists()
    assert not lockfile.lock_path(fleet, "inside").exists()
    assert git(fleet, "rev-parse", "HEAD") == before and git(fleet, "status", "--porcelain") == ""


def test_init_refuses_a_repo_without_origin(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    repo = tmp_path / "lonely"
    git(tmp_path, "init", "-q", str(repo))
    (repo / "README").write_text("x\n")
    commit_all(repo, "lonely")
    result = cli(world, "init", cwd=repo)
    assert result.exit_code != 0
    assert not lockfile.lock_path(world["fleet"], "lonely").exists()


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("git@github.com:Acme/App.git", "github.com/acme/app"),
        ("ssh://git@github.com/acme/app", "github.com/acme/app"),
        ("ssh://git@github.com:22/acme/app.git", "github.com/acme/app"),
        ("https://github.com/acme/app.git/", "github.com/acme/app"),
        ("https://user:token@github.com/acme/app", "github.com/acme/app"),
        ("git://example.com/team/tool.git", "example.com/team/tool"),
    ],
)
def test_origin_url_normalization(url: str, expected: str) -> None:
    from bay_cli import reposource

    assert reposource.normalize_url(url) == expected
    assert reposource.same_repo(url, f"https://{expected}.git")


def test_origin_url_normalization_of_a_local_path(tmp_path: Path) -> None:
    from bay_cli import reposource

    path = tmp_path / "remotes" / "app.git"
    assert reposource.normalize_url(str(path)) == str(path.resolve())[: -len(".git")]
    assert reposource.same_repo(str(path), f"file://{path}")
    assert not reposource.same_repo(str(path), "git@github.com:acme/app.git")


def test_cache_slug_is_stable() -> None:
    from bay_cli import reposource

    forms = [
        "git@github.com:acme/app.git",
        "https://github.com/acme/app",
        "ssh://git@github.com/Acme/App.git",
    ]
    slugs = {reposource.cache_slug(u) for u in forms}
    assert len(slugs) == 1
    (slug,) = slugs
    assert slug.startswith("github.com-acme-app-") and len(slug.rsplit("-", 1)[1]) == 8
    # A known value: the slug is the cache's name on every machine.
    assert slug == reposource.cache_slug("git@github.com:acme/app.git")
    assert reposource.cache_slug("git@github.com:acme/app2.git") != slug
    # Two URLs that read the same after the character swap still differ.
    assert reposource.cache_slug("https://x.com/a-b/c") != reposource.cache_slug(
        "https://x.com/a/b-c"
    )


# ── folder per project ──────────────────────────────────────────────────────


def _in_fleet_with_file(world: dict[str, Path], name: str, files: dict[str, str], extra: str) -> Path:
    folder = world["fleet"] / "projects" / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "bay.toml").write_text(_toml(name, extra))
    for rel, text in files.items():
        (folder / rel).parent.mkdir(parents=True, exist_ok=True)
        (folder / rel).write_text(text)
    commit_all(world["fleet"], f"add {name}")
    return folder


MOUNT = '\n[[mounts]]\npath = "/etc/app/{leaf}"\nfrom = "{src}"\n'


def test_from_is_relative_to_toml_dir(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    # A repo project in a monorepo: from = is relative to apps/api/, not the repo root.
    _repo_project(
        world, tmp_path, "api",
        {
            "apps/api/bay.toml": _toml("api", MOUNT.format(leaf="app.yaml", src="conf/app.yaml")),
            "apps/api/conf/app.yaml": "api: 1\n",
            "conf/app.yaml": "the repo root copy: never read\n",
        },
        toml_path="apps/api/bay.toml",
    )
    # A project in the fleet: from = is relative to projects/<name>/.
    _in_fleet_with_file(
        world, "board", {"conf/board.yaml": "board: 1\n"},
        MOUNT.format(leaf="board.yaml", src="conf/board.yaml"),
    )
    with tempfile.TemporaryDirectory() as tmp:
        made = planmod._materialize(cx_of(world), Path(tmp), {})
        assert made.problems == []
        assert (made.root / "files/api/conf/app.yaml").read_text() == "api: 1\n"
        assert (made.root / "files/board/conf/board.yaml").read_text() == "board: 1\n"
    with planmod.compiled_fleet(cx_of(world)) as comp:
        assert comp.result is not None, comp.errors
        assert comp.result.services["api"]["config_files"] == ["api/conf/app.yaml"]
        assert comp.result.services["board"]["config_files"] == ["board/conf/board.yaml"]
        assert (
            "{{ stack_dir }}/config/api/conf/app.yaml:/etc/app/app.yaml:ro"
            in comp.result.services["api"]["volumes"]
        )


def test_in_fleet_wanted_scope_excludes_lock(world: dict[str, Path], box: FakeBox) -> None:
    _in_fleet(world)
    proj = planmod.load_project(cx_of(world), "status")
    assert proj.scope_spec == ["projects/status", ":(exclude)projects/status/bay.lock"]
    first = planmod.read_wanted(proj, None).commit
    up = applymod.up(proj, planmod.PlanOptions())
    assert up["result"] == "ok"
    # bay up committed projects/status/bay.lock twice; WANTED did not move.
    assert "projects/status/bay.lock" in git(world["fleet"], "log", "-1", "--name-only")
    after = planmod.load_project(cx_of(world), "status")
    assert planmod.read_wanted(after, None).commit == first
    assert planmod.read_wanted(after, None).dirty is False
    shown = applymod.show(after, remote=True)
    assert shown["envs"][0]["status"] == "ok"
    plan = planmod.make_plan(after, planmod.PlanOptions())
    assert plan["steps"] == [] and plan["verdict"] == "auto"


def test_materialize_maps_project_files_into_scratch_files(
    world: dict[str, Path], box: FakeBox
) -> None:
    folder = _in_fleet_with_file(
        world, "board",
        {"rules/a.yaml": "a\n", "rules/b.yaml": "b\n", "site.conf": "conf\n"},
        MOUNT.format(leaf="rules", src="rules") + MOUNT.format(leaf="site.conf", src="site.conf"),
    )
    lock = lockfile.new_lock("board", repo=None)
    # An adopted path keeps today's place under config/ and files/.
    lock["envs"] = {"production": {"adopted": {"files": {"site.conf": "legacy/site.conf"}}}}
    lockfile.write(folder / "bay.lock", lock)
    commit_all(world["fleet"], "board lock")
    with tempfile.TemporaryDirectory() as tmp:
        made = planmod._materialize(cx_of(world), Path(tmp), {})
        assert made.problems == []
        files = made.root / "files"
        assert (files / "board/rules/a.yaml").read_text() == "a\n"
        assert (files / "board/rules/b.yaml").read_text() == "b\n"
        assert (files / "legacy/site.conf").read_text() == "conf\n"
        assert not (files / "board/site.conf").exists()
        # The scratch lock is the pin as it is now.
        assert json.loads((made.root / "projects/board/bay.lock").read_text()) == lock
    with planmod.compiled_fleet(cx_of(world)) as comp:
        assert comp.result is not None, comp.errors
        board = comp.result.services["board"]
        assert board["config_files"] == ["board/rules/a.yaml", "board/rules/b.yaml", "legacy/site.conf"]
        assert "{{ stack_dir }}/config/legacy/site.conf:/etc/app/site.conf:ro" in board["volumes"]
        # The deploy copies config files from this scratch files/.
        assert (comp.files_root / "board/rules/a.yaml").read_text() == "a\n"


def test_materialize_uses_head_not_working_tree(world: dict[str, Path], box: FakeBox) -> None:
    folder = _in_fleet_with_file(
        world, "board", {"site.conf": "committed\n"}, MOUNT.format(leaf="site.conf", src="site.conf")
    )
    (folder / "site.conf").write_text("uncommitted\n")
    (folder / "draft.conf").write_text("never committed\n")
    with tempfile.TemporaryDirectory() as tmp:
        made = planmod._materialize(cx_of(world), Path(tmp), {})
        assert (made.root / "files/board/site.conf").read_text() == "committed\n"
        assert not (made.root / "projects/board/draft.conf").exists()


def test_from_fleet_prefix_resolves_to_fleet_files(world: dict[str, Path], box: FakeBox) -> None:
    shared = world["fleet"] / "files" / "shared" / "rules.yaml"
    shared.parent.mkdir(parents=True)
    shared.write_text("rules: 1\n")
    _in_fleet_with_file(world, "board", {}, MOUNT.format(leaf="rules.yaml", src="fleet:shared/rules.yaml"))
    with planmod.compiled_fleet(cx_of(world)) as comp:
        assert comp.result is not None, comp.errors
        board = comp.result.services["board"]
        assert board["config_files"] == ["shared/rules.yaml"]
        assert "{{ stack_dir }}/config/shared/rules.yaml:/etc/app/rules.yaml:ro" in board["volumes"]
        assert (comp.files_root / "shared/rules.yaml").read_text() == "rules: 1\n"
    shared.unlink()
    commit_all(world["fleet"], "drop the shared file")
    with planmod.compiled_fleet(cx_of(world)) as comp:
        assert comp.result is None
        assert any("from = 'fleet:shared/rules.yaml' cannot be listed" in e for e in comp.errors)


def test_old_files_place_is_read_with_a_deprecation_note(
    world: dict[str, Path], box: FakeBox
) -> None:
    old = world["fleet"] / "files" / "board" / "site.conf"
    old.parent.mkdir(parents=True)
    old.write_text("old place\n")
    _in_fleet_with_file(world, "board", {}, MOUNT.format(leaf="site.conf", src="site.conf"))
    with planmod.compiled_fleet(cx_of(world)) as comp:
        assert comp.result is not None, comp.errors
        assert comp.result.services["board"]["config_files"] == ["board/site.conf"]
        notes = [n for n in comp.notes if "old place" in n]
        assert notes == [
            "board: files/board/site.conf is the old place of from = 'site.conf'; "
            "move it beside the bay.toml (projects/board/site.conf)"
        ]
        assert (comp.files_root / "board/site.conf").read_text() == "old place\n"
    plan = planmod.make_plan(planmod.load_project(cx_of(world), "board"), planmod.PlanOptions())
    assert any("is the old place" in n for n in plan["notes"])
    assert plan["blockers"] == []


def _gatus_moved(world: dict[str, Path]) -> tuple[Path, str]:
    """``gatus`` and ``other`` in the fleet, deployed with the file in the old place, then moved.

    The lock of ``gatus`` pins the fleet commit where ``config.yaml`` lived at
    ``files/gatus/``. A later commit (the fleet HEAD) moved it beside the toml.
    """
    fleet = world["fleet"]
    old = fleet / "files" / "gatus" / "config.yaml"
    old.parent.mkdir(parents=True)
    old.write_text("checks: old\n")
    _in_fleet_with_file(world, "gatus", {}, MOUNT.format(leaf="config.yaml", src="config.yaml"))
    _in_fleet_with_file(world, "other", {}, "")
    with planmod.compiled_fleet(cx_of(world)) as comp:
        assert comp.result is not None, comp.errors
        (fleet / GENERATED_SERVICES).write_text(comp.result.text())
    commit_all(fleet, "compile")
    up = applymod.up(planmod.load_project(cx_of(world), "other"), planmod.PlanOptions())
    assert up["result"] == "ok", up
    pinned = lockfile.read(lockfile.lock_path(fleet, "gatus"))
    assert pinned is not None and pinned["commit"]
    git(fleet, "mv", "files/gatus/config.yaml", "projects/gatus/config.yaml")
    (fleet / "projects" / "gatus" / "config.yaml").write_text("checks: new\n")
    commit_all(fleet, "move the gatus config beside its toml")
    return fleet, str(pinned["commit"])


def test_pinned_in_fleet_project_reads_moved_mount_from_fleet_head(
    world: dict[str, Path], box: FakeBox
) -> None:
    fleet, pin = _gatus_moved(world)
    assert not git(fleet, "ls-tree", "-r", "--name-only", pin, "--", "projects/gatus/config.yaml")
    # The compile reads gatus at its pin, and its file where the fleet HEAD has it.
    with planmod.compiled_fleet(cx_of(world)) as comp:
        assert comp.result is not None, comp.errors
        assert comp.commits["gatus"] == pin
        gatus = comp.result.services["gatus"]
        assert gatus["config_files"] == ["gatus/config.yaml"]
        assert "{{ stack_dir }}/config/gatus/config.yaml:/etc/app/config.yaml:ro" in gatus["volumes"]
        assert (comp.files_root / "gatus/config.yaml").read_text() == "checks: new\n"
        assert not [n for n in comp.notes if "old place" in n]
    # A plan for ANOTHER project is not blocked by it.
    plan = planmod.make_plan(planmod.load_project(cx_of(world), "other"), planmod.PlanOptions())
    assert plan["blockers"] == [], plan["blockers"]
    assert plan["verdict"] == "auto" and plan["steps"] == []
    # bay up of that project deploys the file from the fleet HEAD, at the same box path.
    up = applymod.up(planmod.load_project(cx_of(world), "other"), planmod.PlanOptions())
    assert up["result"] == "ok"
    assert box.config_files[-1] == {"gatus/config.yaml": b"checks: new\n"}
    # gatus keeps its pin: a project in the fleet moves only with its own bay up.
    raw = lockfile.read(lockfile.lock_path(fleet, "gatus"))
    assert raw is not None and raw["commit"] == pin


def test_moved_mount_is_a_zero_step_plan_for_the_project_itself(
    world: dict[str, Path], box: FakeBox
) -> None:
    _gatus_moved(world)
    plan = planmod.make_plan(planmod.load_project(cx_of(world), "gatus"), planmod.PlanOptions())
    assert plan["blockers"] == [], plan["blockers"]
    assert plan["verdict"] == "auto" and plan["steps"] == []
    assert not [n for n in plan["notes"] if "old place" in n]


def test_deploy_reads_the_scratch_files_of_the_compile(
    world: dict[str, Path], box: FakeBox
) -> None:
    # The file lives only beside the toml; the fleet's own files/ has no copy.
    _in_fleet_with_file(
        world, "board", {"site.conf": "new\n"}, MOUNT.format(leaf="site.conf", src="site.conf")
    )
    assert not (world["fleet"] / "files" / "board").exists()
    plan = planmod.make_plan(planmod.load_project(cx_of(world), "board"), planmod.PlanOptions())
    assert plan["blockers"] == [] and plan["verdict"] == "auto"
    up = applymod.up(planmod.load_project(cx_of(world), "board"), planmod.PlanOptions())
    assert up["result"] == "ok"
    # The deploy got the scratch files/ with files/<name>/<from> at the commit.
    assert box.config_files[-1] == {"board/site.conf": b"new\n"}


def test_uncommitted_file_is_a_note_not_deployed(world: dict[str, Path], box: FakeBox) -> None:
    folder = _in_fleet_with_file(
        world, "board", {"site.conf": "committed\n"}, MOUNT.format(leaf="site.conf", src="site.conf")
    )
    (folder / "site.conf").write_text("edited\n")
    (world["fleet"] / "files" / "extra").mkdir(parents=True)
    (world["fleet"] / "files" / "extra" / "new.yaml").write_text("x\n")
    plan = planmod.make_plan(planmod.load_project(cx_of(world), "board"), planmod.PlanOptions())
    # The only blocker is the dirty fleet (since 2.12), which --allow-dirty skips.
    assert [g["reason"] for g in plan["run_blockers"]] == ["dirty"]
    assert plan["blockers"] == [plan["run_blockers"][0]["message"]]
    assert "uncommitted file projects/board/site.conf is not deployed; commit it first" in plan["notes"]
    assert "uncommitted file files/extra/new.yaml is not deployed; commit it first" in plan["notes"]
    # bay up refuses the dirty fleet; with --allow-dirty the committed file deploys.
    with pytest.raises(applymod.Refused) as err:
        applymod.up(planmod.load_project(cx_of(world), "board"), planmod.PlanOptions())
    assert err.value.reason == "dirty"
    applymod.up(
        planmod.load_project(cx_of(world), "board"), planmod.PlanOptions(), allow_dirty=True
    )
    assert box.config_files[-1] == {"board/site.conf": b"committed\n"}


def _capture_playbook(
    monkeypatch: pytest.MonkeyPatch, on_deploy: Any = None
) -> list[dict[str, Any]]:
    from types import SimpleNamespace

    from bay_cli.commands import ops, validate

    calls: list[dict[str, Any]] = []

    def fake_run(cx: Context, playbook: str, env: str, tags: Any, extra: list[str], **kw: Any) -> None:
        if on_deploy is not None and playbook == "deploy" and "--check" not in extra:
            on_deploy(cx, env)  # the box writes its receipt
        root = None
        for i, arg in enumerate(extra):
            if arg == "-e" and "bay_config_files_root" in extra[i + 1]:
                root = Path(json.loads(extra[i + 1])["bay_config_files_root"])
        calls.append(
            {
                "tags": tags,
                "extra": list(extra),
                "root": root,
                "files": None
                if root is None
                else sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()),
            }
        )

    monkeypatch.setattr(validate, "run_validation", lambda *a, **k: SimpleNamespace(total_issues=0))
    monkeypatch.setattr(ops, "_run_playbook", fake_run)
    monkeypatch.setattr(ops, "_invalidate_rig_cache", lambda *_: None)
    monkeypatch.setattr(ops, "_run_post_deploy_healthcheck", lambda *a, **k: None)
    return calls


def test_up_and_box_check_pass_bay_config_files_root(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    _in_fleet_with_file(
        world, "board", {"site.conf": "new\n"}, MOUNT.format(leaf="site.conf", src="site.conf")
    )
    calls = _capture_playbook(monkeypatch, on_deploy=box.deploy)
    monkeypatch.setattr(applymod, "default_deploy", _REAL_DEFAULT_DEPLOY)
    monkeypatch.setattr(planmod, "read_box_predictions", lambda _d: [])
    proj = planmod.load_project(cx_of(world), "board")
    planmod.make_plan(proj, planmod.PlanOptions(box_check=True))
    applymod.up(planmod.load_project(cx_of(world), "board"), planmod.PlanOptions())
    check, deploy = calls
    assert "--check" in check["extra"] and "--check" not in deploy["extra"]
    for call in (check, deploy):
        # The scratch files/ existed while the playbook ran, with the mapped file.
        assert call["root"] is not None and call["root"].name == "files"
        assert call["files"] == ["board/site.conf"]
        assert not call["root"].is_relative_to(world["fleet"])
        # It is removed afterwards, as the other scratch dirs are.
        assert not call["root"].exists()


def _fleet_bytes(fleet: Path) -> dict[str, Any]:
    """HEAD, status and every work tree byte (git and the repo cache left out)."""
    files = {
        p.relative_to(fleet).as_posix(): p.read_bytes()
        for p in sorted(fleet.rglob("*"))
        if p.is_file() and p.relative_to(fleet).parts[0] not in (".git", ".bay-cache")
    }
    return {
        "head": git(fleet, "rev-parse", "HEAD"),
        "status": git(fleet, "status", "--porcelain=v1", "--untracked-files=all"),
        "files": files,
    }


def _plain_deploy(
    world: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    *before: str,
    after: tuple[str, ...] = (),
) -> tuple[Any, list[dict[str, Any]], list[Path | None]]:
    """``bay deploy [before] production [after]`` with the playbook, the validation
    and the rig check faked. Returns the result, the playbook calls and the
    ``config_files_root`` of each validation."""
    from types import SimpleNamespace

    from bay_cli.commands import ops, validate

    calls = _capture_playbook(monkeypatch)
    roots: list[Path | None] = []

    def fake_validation(*_: Any, config_files_root: Path | None = None, **__: Any) -> Any:
        roots.append(config_files_root)
        return SimpleNamespace(total_issues=0)

    monkeypatch.setattr(validate, "run_validation", fake_validation)
    monkeypatch.setattr(ops, "_check_rig_state", lambda *_: False)
    monkeypatch.setattr(ops, "_record_rig_matched", lambda *_: None)
    result = runner.invoke(
        app,
        ["--fleet", str(world["fleet"]), "deploy", *before, "--skip-healthcheck", "production",
         *after],
    )
    return result, calls, roots


@pytest.mark.parametrize(
    "flags", [(), ("--rig",), ("--tags", "deploy_stack"), ("--tags", "traefik,all")]
)
def test_plain_bay_deploy_ships_a_file_beside_the_toml(
    world: dict[str, Path], monkeypatch: pytest.MonkeyPatch, flags: tuple[str, ...]
) -> None:
    # The file lives only beside the toml (the gatus case): the fleet's own
    # files/ has no copy, so the role default `<fleet>/files` misses it.
    _in_fleet_with_file(
        world, "board", {"site.conf": "new\n"}, MOUNT.format(leaf="site.conf", src="site.conf")
    )
    assert not (world["fleet"] / "files" / "board").exists()
    before = _fleet_bytes(world["fleet"])
    result, calls, roots = _plain_deploy(world, monkeypatch, *flags)
    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    (call,) = calls
    # The playbook got the scratch files/, and it held the mapped file while it ran.
    assert call["root"] is not None and call["root"].name == "files"
    assert call["files"] == ["board/site.conf"]
    assert not call["root"].is_relative_to(world["fleet"])
    # The validation checked the same folder.
    assert roots == [call["root"]]
    # It is removed when the command ends.
    assert not call["root"].exists()
    # The compile wrote nothing into the fleet: no services.yml, no plan record.
    assert _fleet_bytes(world["fleet"]) == before


def _break_the_compile(world: dict[str, Path]) -> None:
    folder = world["fleet"] / "projects" / "broken"
    folder.mkdir(parents=True)
    (folder / "bay.toml").write_text("this is = [not toml\n")
    commit_all(world["fleet"], "a broken project")


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (("--tags", "headscale"), ()),
        (("--tags", "traefik"), ()),
        (("--tags", "headscale,traefik"), ()),
        ((), ("--", "--skip-tags", "deploy_stack")),
        ((), ("--", "--skip-tags=deploy_stack")),
    ],
)
def test_deploy_that_skips_deploy_stack_does_not_compile(
    world: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    before: tuple[str, ...],
    after: tuple[str, ...],
) -> None:
    # The compile is broken, and a run that never reaches the task still deploys.
    _break_the_compile(world)

    def no_compile(*_: Any, **__: Any) -> Any:
        raise AssertionError("compiled for a run that skips deploy_stack")

    monkeypatch.setattr(planmod, "compiled_fleet", no_compile)
    result, calls, roots = _plain_deploy(world, monkeypatch, *before, after=after)
    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert calls[0]["root"] is None
    assert not any("bay_config_files_root" in a for a in calls[0]["extra"])
    assert roots == [None]


@pytest.mark.parametrize("flags", [(), ("--tags", "deploy_stack"), ("--skip-validate",)])
def test_deploy_stops_before_the_playbook_when_the_compile_fails(
    world: dict[str, Path], monkeypatch: pytest.MonkeyPatch, flags: tuple[str, ...]
) -> None:
    _break_the_compile(world)
    before = _fleet_bytes(world["fleet"])
    result, calls, roots = _plain_deploy(world, monkeypatch, *flags)
    assert result.exit_code != 0
    assert "compile failed" in str(result.exception) + result.output
    assert "projects/broken/bay.toml" in result.output
    # No fallback to <fleet>/files: nothing ran at all.
    assert calls == [] and roots == []
    assert _fleet_bytes(world["fleet"]) == before


def test_config_files_task_reads_the_var_with_the_fleet_default() -> None:
    tasks = yaml.safe_load((ROOT / "roles/deploy_stack/tasks/config_files.yml").read_text())
    copy = next(t for t in tasks if t.get("name") == "Deploy config files")
    assert copy["ansible.builtin.copy"]["src"] == (
        "{{ bay_config_files_root | default(bay_fleet_root ~ '/files') }}/{{ item }}"
    )


def test_fleet_format_2_written_and_unknown_refused(world: dict[str, Path], box: FakeBox) -> None:
    from bay_cli import layout
    from bay_cli.fleet import FleetError, load_fleet_file

    text = (world["fleet"] / "bay.fleet.toml").read_text()
    assert text.splitlines()[:2] == ['name = "testfleet"', "format = 2"]
    assert load_fleet_file(world["fleet"])["format"] == 2
    # A minimal edit: comments and order stay.
    src = '# head\nname = "x"  # the name\ndefault_box = "b"\n\n[boxes.b]\nformat = "kept"\n'
    assert layout.with_format(src) == (
        '# head\nname = "x"  # the name\nformat = 2\ndefault_box = "b"\n\n[boxes.b]\nformat = "kept"\n'
    )
    assert layout.with_format('name = "x"\nformat = 1\n') == 'name = "x"\nformat = 2\n'
    # A format this CLI does not know is refused, before anything is read.
    (world["fleet"] / "bay.fleet.toml").write_text(text.replace("format = 2", "format = 3"))
    with pytest.raises(FleetError, match="format: is 3, but this Bay knows formats up to 2"):
        load_fleet_file(world["fleet"])
    result = cli(world, "plan", "--json")
    assert result.exit_code != 0 and "knows formats up to 2" in result.output


def _flat_fleet(world: dict[str, Path]) -> Path:
    """Put webapp's lock back in the old flat place, as a 2.0 fleet has it."""
    fleet = world["fleet"]
    lock = lockfile.lock_path(fleet, "webapp")
    v1 = {**json.loads(lock.read_text()), "lock_version": 1, "local_path": None}
    git(fleet, "rm", "-q", str(lock.relative_to(fleet)))
    (fleet / "projects" / "webapp.lock").write_text(json.dumps(v1, indent=2) + "\n")
    toml = fleet / "bay.fleet.toml"
    toml.write_text(toml.read_text().replace("format = 2\n", ""))
    commit_all(fleet, "a 2.0 fleet")
    return fleet


def test_lock_moves_into_project_folder(world: dict[str, Path], box: FakeBox) -> None:
    fleet = _flat_fleet(world)
    before = git(fleet, "rev-parse", "HEAD")
    # A reader reads the flat lock and moves nothing.
    assert make(world)["blockers"] == []
    assert git(fleet, "rev-parse", "HEAD") == before
    up = do_up(world)  # the first writing command moves them
    assert up["result"] == "ok"
    assert up["notes"][0].startswith("fleet layout: moved projects/webapp.lock")
    assert not (fleet / "projects" / "webapp.lock").exists()
    assert (fleet / "projects" / "webapp" / "bay.lock").is_file()
    assert "format = 2" in (fleet / "bay.fleet.toml").read_text()
    migration = git(fleet, "rev-list", "--reverse", f"{before}..HEAD").split()[0]
    assert git(fleet, "log", "-1", "--format=%s", migration) == (
        "bay: move locks into project folders"
    )
    changed = git(fleet, "show", "--name-status", "--format=", migration).splitlines()
    assert sorted(changed) == sorted(
        ["M\tbay.fleet.toml", "R100\tprojects/webapp.lock\tprojects/webapp/bay.lock"]
    )
    assert git(fleet, "status", "--porcelain") == ""
    # The move kept the content; the up's own write stored version 2.
    moved = json.loads(git(fleet, "show", f"{migration}:projects/webapp/bay.lock"))
    assert moved["lock_version"] == 1
    assert lock_of(world)["lock_version"] == 2
    # A second run has nothing to move.
    assert not any(n.startswith("fleet layout:") for n in do_up(world)["notes"])


def test_show_and_plan_do_not_migrate(world: dict[str, Path], box: FakeBox) -> None:
    """S3: readers read the flat lock, move nothing and say once that a move is pending."""
    from bay_cli import layout

    do_up(world)
    fleet = _flat_fleet(world)
    head = git(fleet, "rev-parse", "HEAD")
    layout._noted.clear()
    shown = cli(world, "show", "--no-remote")
    assert shown.exit_code == 0, shown.output
    assert layout.PENDING_NOTE in shown.stderr
    layout._noted.clear()
    planned = cli(world, "plan", "--json", "--no-remote")
    assert planned.exit_code == 0, planned.output
    assert planned.stderr.count(layout.PENDING_NOTE) == 1
    plan = json.loads(planned.stdout)
    assert plan["steps"] == [] and plan["pinned"]["commit"] == lock_of_flat(fleet)["commit"]
    assert not any(n.startswith("fleet layout:") for n in plan["notes"])
    # The whole-environment plan reads it too.
    env_plan = planmod.make_env_plan(cx_of(world), planmod.PlanOptions(read_running=False))
    assert [p["name"] for p in env_plan["projects"]] == ["webapp"]
    assert git(fleet, "rev-parse", "HEAD") == head
    assert (fleet / "projects" / "webapp.lock").is_file()
    assert not (fleet / "projects" / "webapp" / "bay.lock").exists()
    assert git(fleet, "status", "--porcelain", "--", ".", ":!plans") == ""


def lock_of_flat(fleet: Path) -> dict[str, Any]:
    return json.loads((fleet / "projects" / "webapp.lock").read_text())


def test_up_migrates_after_behind_check(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    """S3: a writer moves the locks only on a fleet that is not behind its remote."""
    from bay_cli.errors import BayError

    fleet = _flat_fleet(world)
    remote = tmp_path / "fleet-remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(fleet, "remote", "add", "origin", str(remote))
    git(fleet, "push", "-q", "-u", "origin", "main")
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(remote), str(other))
    (other / "note.txt").write_text("x\n")
    commit_all(other, "elsewhere")
    git(other, "push", "-q", "origin", "main")

    head = git(fleet, "rev-parse", "HEAD")
    compiled = cli(world, "compile", cwd=fleet)
    assert compiled.exit_code != 0 and "behind its remote" in str(compiled.exception)
    assert isinstance(compiled.exception, BayError)
    assert git(fleet, "rev-parse", "HEAD") == head
    assert (fleet / "projects" / "webapp.lock").is_file()

    # Since 2.12 bay up fast-forwards a fleet that is only behind, then migrates.
    up = do_up(world)
    assert up["result"] == "ok"
    assert up["fleet_sync"]["pulled"] == 1 and up["fleet_sync"]["from"] == head
    assert up["notes"][0].startswith("fleet layout: moved projects/webapp.lock")
    assert (fleet / "projects" / "webapp" / "bay.lock").is_file()
    log = git(fleet, "log", "--format=%s").splitlines()
    assert "bay: move locks into project folders" in log
    assert git(remote, "rev-parse", "main") == git(fleet, "rev-parse", "HEAD")


def test_compile_migrates_the_layout(world: dict[str, Path], box: FakeBox) -> None:
    fleet = _flat_fleet(world)
    result = cli(world, "compile", cwd=fleet)
    assert result.exit_code == 0, result.output
    assert "fleet layout: moved projects/webapp.lock" in result.stderr
    assert (fleet / "projects" / "webapp" / "bay.lock").is_file()


def test_layout_migration_dry_run_changes_nothing(world: dict[str, Path], box: FakeBox) -> None:
    from bay_cli import layout

    fleet = _flat_fleet(world)
    head = git(fleet, "rev-parse", "HEAD")
    dry = layout.migrate(fleet, dry_run=True)
    assert dry.moves == [("projects/webapp.lock", "projects/webapp/bay.lock")]
    assert dry.set_format and dry.commit is None
    assert dry.lines() == [
        "would move projects/webapp.lock to projects/webapp/bay.lock",
        "would set format = 2 in bay.fleet.toml",
    ]
    assert (fleet / "projects" / "webapp.lock").is_file()
    assert git(fleet, "rev-parse", "HEAD") == head
    assert git(fleet, "status", "--porcelain") == ""
    done = layout.migrate(fleet)
    assert done.commit == git(fleet, "rev-parse", "HEAD") != head
    assert not layout.migrate(fleet).changed


def test_layout_refuses_both_lock_forms(world: dict[str, Path], box: FakeBox) -> None:
    from bay_cli import layout
    from bay_cli.errors import BayError

    fleet = world["fleet"]
    flat = fleet / "projects" / "webapp.lock"
    flat.write_text(lockfile.lock_path(fleet, "webapp").read_text())
    commit_all(fleet, "both forms")
    with pytest.raises(BayError, match="webapp"):
        layout.migrate(fleet)
    with pytest.raises(BayError, match="both places"):
        make(world)
    assert flat.is_file()


def test_layout_refuses_a_dirty_fleet_file(world: dict[str, Path], box: FakeBox) -> None:
    from bay_cli import layout
    from bay_cli.errors import BayError

    fleet = _flat_fleet(world)
    toml = fleet / "bay.fleet.toml"
    toml.write_text(toml.read_text() + "# an edit in progress\n")
    with pytest.raises(BayError, match="uncommitted changes"):
        layout.migrate(fleet)
    assert (fleet / "projects" / "webapp.lock").is_file()


def test_doctor_lists_v1_leftovers(tmp_path: Path) -> None:
    from bay_cli.commands.doctor import v1_leftovers

    assert v1_leftovers(tmp_path) == []
    (tmp_path / "bin").mkdir()
    (tmp_path / ".bay-version").write_text("v0.10.0\n")
    assert v1_leftovers(tmp_path) == ["bin", ".bay-version"]


# ── 2.1: box move, whole-environment plan, cross-project risk, plans prune ──

TWO_BOXES = FLEET_TOML.replace(
    '[boxes.box-1]\nenv = "production"\n',
    '[boxes.box-1]\nenv = "production"\ngroup = "one"\n\n'
    '[boxes.box-2]\nenv = "production"\ngroup = "two"\n',
).replace('box = "box-1"\nimage = "postgres:16"', 'box = ["box-1", "box-2"]\nimage = "postgres:16"')

VOLUME_MOUNT = '[[mounts]]\npath = "/data"\nvolume = "data"\nbackup = false\n\n'


def _recompile(world: dict[str, Path], message: str) -> None:
    with planmod.compiled_fleet(cx_of(world)) as comp:
        assert comp.result is not None, comp.errors
        (world["fleet"] / GENERATED_SERVICES).write_text(comp.result.text())
    commit_all(world["fleet"], message)


def _moving_app(world: dict[str, Path], *, volumes: bool = True, database: bool = True) -> None:
    """The webapp runs on box-1 (pinned by a bay up), then bay.toml asks for box-2."""
    (world["fleet"] / "bay.fleet.toml").write_text(TWO_BOXES)
    commit_all(world["fleet"], "two boxes")
    _recompile(world, "compile two boxes")
    if not database:
        edit_app(world, 'needs = ["postgres"]\n', "")
    if not volumes:
        edit_app(world, VOLUME_MOUNT, "")
    do_up(world)
    assert lock_of(world)["envs"]["production"]["box"] == "box-1"
    edit_app(world, "[deploy.production]\n", '[deploy.production]\nbox = "box-2"\n')


def _kinds(plan: dict[str, Any]) -> set[tuple[str, str, str, str | None]]:
    return {(s["kind"], s["action"], s["risk"], s["project"]) for s in plan["steps"]}


def test_box_change_is_a_move_step(world: dict[str, Path], box: FakeBox) -> None:
    _moving_app(world)
    plan = make(world)
    moves = [s for s in plan["steps"] if s["kind"] == "move"]
    assert len(moves) == 1
    assert (moves[0]["action"], moves[0]["project"]) == ("move", "webapp")
    assert moves[0]["resource"] == "box-1 -> box-2"
    assert plan["steps"][0] is moves[0]  # the move leads the plan
    assert (plan["box"], plan["box_env"]) == ("box-2", "production")
    move = plan["moves"][0]
    assert (move["from"], move["to"], move["env"]) == ("box-1", "box-2", "production")
    # The old box loses the container, the new box gets it.
    assert ("container", "remove", "destructive", "webapp") in _kinds(plan)
    assert ("container", "create", "safe", "webapp") in _kinds(plan)
    jsonschema.validate(plan, PLAN_SCHEMA)
    # The compiler alone keeps the pinned box: a stray edit moves nothing.
    with planmod.compiled_fleet(cx_of(world)) as comp:
        assert comp.result is not None, comp.errors
        assert comp.result.services["webapp"]["regions"] == ["one"]


def test_move_with_volumes_is_destructive_and_blocked(world: dict[str, Path], box: FakeBox) -> None:
    _moving_app(world, database=False)
    plan = make(world)
    move = plan["moves"][0]
    assert move["risk"] == "destructive"
    assert (move["volumes"], move["databases"]) == (["webapp-data"], [])
    assert ("move", "move", "destructive", "webapp") in _kinds(plan)
    assert plan["verdict"] == "blocked"
    blocker = next(b for b in plan["blockers"] if "moves from box box-1" in b)
    assert "volumes webapp-data" in blocker and "--data keep" in blocker
    result = cli(world, "plan", "--json")
    assert result.exit_code == 20


def test_move_with_database_is_destructive_and_blocked(
    world: dict[str, Path], box: FakeBox
) -> None:
    _moving_app(world, volumes=False)
    plan = make(world)
    move = plan["moves"][0]
    assert move["risk"] == "destructive" and move["volumes"] == []
    assert move["databases"] == [{"name": "webapp", "resource": "postgres"}]
    assert plan["verdict"] == "blocked"
    blocker = next(b for b in plan["blockers"] if "moves from box box-1" in b)
    assert "database webapp" in blocker and "--data keep" in blocker


def test_move_without_data_is_shared(world: dict[str, Path], box: FakeBox) -> None:
    _moving_app(world, volumes=False, database=False)
    plan = make(world)
    assert plan["moves"][0]["risk"] == "shared"
    assert ("move", "move", "shared", "webapp") in _kinds(plan)
    assert not plan["blockers"]
    assert (plan["verdict"], plan["exit_code"]) == ("approve", 10)


def test_data_keep_unblocks_move_and_data_move_refused(
    world: dict[str, Path], box: FakeBox
) -> None:
    from bay_cli.errors import BayError

    _moving_app(world)
    plan = make(world, data="keep")
    assert not plan["blockers"]
    # The old containers are still removed: approve stays required.
    assert (plan["verdict"], plan["exit_code"]) == ("approve", 10)
    assert plan["moves"][0]["data"] == "keep"
    notes = " ".join(plan["notes"])
    # The volume as Docker names it on the old box: <stack_name>_<volume>.
    assert "docker volume rm testfleet_webapp-data" in notes and "DROP DATABASE webapp" in notes
    assert "after the move, volumes testfleet_webapp-data and database webapp" in notes
    # A stack name set for the box env wins over group_vars/all.
    (world["fleet"] / "group_vars" / "production" / "main.yml").write_text(
        "---\nstack_name: prodstack\n"
    )
    assert planmod.stack_name(cx_of(world), "production") == "prodstack"
    assert planmod.stack_name(cx_of(world), "nowhere") == "testfleet"
    assert planmod.move_notes(plan["moves"][0], "prodstack")[1].endswith(
        "docker volume rm prodstack_webapp-data"
    )

    with pytest.raises(BayError, match="deferred"):
        make(world, data="move")
    for verb in ("plan", "up"):
        refused = cli(world, verb, "--data", "move", "--json")
        assert refused.exit_code != 0
        assert "deferred" in json.loads(refused.stdout)["error"]
    assert box.deploys == ["production"]  # only the first up deployed


def test_up_applies_move_and_writes_lock_box(world: dict[str, Path], box: FakeBox) -> None:
    _moving_app(world)
    first = lock_of(world)["envs"]["production"]["plan_id"]
    planned = json.loads(cli(world, "plan", "--data", "keep", "--json").stdout)
    assert planned["verdict"] == "approve"
    assert cli(world, "approve", planned["plan_id"], "--reason", "test data").exit_code == 0
    done = cli(world, "up", "--data", "keep", "--json")
    assert done.exit_code == 0, done.output
    record = lock_of(world)["envs"]["production"]
    assert record["box"] == "box-2"
    assert record["previous"]["plan_id"] == first
    services = yaml.safe_load(
        (world["fleet"] / GENERATED_SERVICES).read_text().split("\n", 1)[1]
    )
    assert services["services"]["webapp"]["regions"] == ["two"]
    # One box env holds both boxes: one deploy, and its reconciler removes
    # the container that left box-1.
    assert box.deploys == ["production", "production"]
    again = make(world)
    assert "moves" not in again and not any(s["kind"] == "move" for s in again["steps"])


def _two_in_fleet(world: dict[str, Path]) -> None:
    for name in ("alpha", "beta"):
        path = world["fleet"] / "projects" / name / "bay.toml"
        path.parent.mkdir()
        path.write_text(STATUS_TOML.replace("status", name))
    commit_all(world["fleet"], "add alpha and beta")
    _recompile(world, "compile")


def _edit_both(world: dict[str, Path], old: str, new: str) -> None:
    for name in ("alpha", "beta"):
        path = world["fleet"] / "projects" / name / "bay.toml"
        path.write_text(path.read_text().replace(old, new))
    commit_all(world["fleet"], f"alpha and beta: {new.strip()}")


def test_cross_project_step_keeps_own_risk_and_verdict_auto(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    _two_in_fleet(world)
    _edit_both(world, 'health = "none"\n', 'health = "none"\nmemory = "256m"\n')
    anywhere = tmp_path / "anywhere"
    anywhere.mkdir()
    result = cli(world, "plan", "--project", "alpha", "--json", cwd=anywhere)
    plan = json.loads(result.stdout)
    by_container = {s["container"]: s for s in plan["steps"] if s["kind"] == "container"}
    assert (by_container["alpha"]["risk"], by_container["alpha"]["project"]) == ("safe", "alpha")
    assert (by_container["beta"]["risk"], by_container["beta"]["project"]) == ("safe", "beta")
    assert "mem_limit" in by_container["beta"]["reason"]
    assert (plan["verdict"], result.exit_code) == ("auto", 0)


def test_cpus_change_plans_as_a_safe_container_update(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    _two_in_fleet(world)
    _edit_both(world, 'health = "none"\n', 'health = "none"\ncpus = 1.5\n')
    anywhere = tmp_path / "anywhere"
    anywhere.mkdir()
    result = cli(world, "plan", "--project", "alpha", "--json", cwd=anywhere)
    plan = json.loads(result.stdout)
    by_container = {s["container"]: s for s in plan["steps"] if s["kind"] == "container"}
    for name in ("alpha", "beta"):
        assert by_container[name]["risk"] == "safe"
    assert "cpus" in by_container["beta"]["reason"]
    assert (plan["verdict"], result.exit_code) == ("auto", 0)


def test_projectless_plan_covers_whole_env(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    _two_in_fleet(world)
    anywhere = tmp_path / "anywhere"
    anywhere.mkdir()
    assert cli(world, "up", "--project", "alpha", "--json", cwd=anywhere).exit_code == 0
    _edit_both(world, 'MODE = "one"', 'MODE = "two"')

    result = cli(world, "plan", "--json", cwd=world["fleet"])
    plan = json.loads(result.stdout)
    assert result.exit_code in (0, 10) and result.exit_code == plan["exit_code"]
    assert plan["project"] is None
    assert [p["name"] for p in plan["projects"]] == ["alpha", "beta", "webapp"]
    jsonschema.validate(plan, PLAN_SCHEMA)
    updates = {
        s["project"]: s
        for s in plan["steps"]
        if (s["kind"], s["action"]) == ("container", "update")
    }
    assert set(updates) == {"alpha", "beta"}
    assert all(s["project"] for s in plan["steps"] if s["kind"] != "tailnet")
    # alpha and beta change safely, webapp is new: nothing needs approval.
    assert (plan["verdict"], result.exit_code) == ("auto", 0)

    # Standing in the fleet directory, with no --fleet at all, is the same plan.
    old = Path.cwd()
    os.chdir(world["fleet"])
    try:
        here = runner.invoke(app, ["plan", "--json"])
    finally:
        os.chdir(old)
    assert json.loads(here.stdout)["plan_id"] == plan["plan_id"]

    # bay up <env> with no --project applies that plan id.
    done = cli(world, "up", "--plan-id", plan["plan_id"], "--json", cwd=world["fleet"])
    assert done.exit_code == 0, done.output
    doc = json.loads(done.stdout)
    assert doc["project"] is None and doc["projects"] == ["alpha", "beta", "webapp"]
    assert git(world["fleet"], "log", "--format=%s", "-2").splitlines()[1] == (
        "bay: up production (3 projects)"
    )
    for name in ("alpha", "beta"):
        raw = lockfile.read(lockfile.lock_path(world["fleet"], name))
        assert raw is not None and raw["envs"]["production"]["plan_id"] == plan["plan_id"]
    assert lock_of(world)["commit"] == git(world["app"], "rev-parse", "HEAD")
    after = json.loads(cli(world, "plan", "--json", cwd=world["fleet"]).stdout)
    assert [s for s in after["steps"] if s["kind"] != "tailnet"] == []

    # In an app repo, a project-less plan keeps its one-project meaning.
    assert json.loads(cli(world, "plan", "--json").stdout)["project"] == "webapp"


def _fake_records(world: dict[str, Path], count: int) -> list[str]:
    plans = world["fleet"] / "plans"
    plans.mkdir(exist_ok=True)
    ids = [f"{i:012x}" for i in range(1, count + 1)]
    for i, pid in enumerate(ids):
        stamp = f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}Z"
        (plans / f"{pid}.json").write_text(json.dumps({"plan_id": pid, "created_at": stamp}))
    return ids


def test_plans_prune_keeps_last_50_and_lock_referenced(
    world: dict[str, Path], box: FakeBox
) -> None:
    do_up(world)
    ids = _fake_records(world, 60)
    commit_all(world["fleet"], "old plans")
    raw = lock_of(world)
    record = raw["envs"]["production"]
    real = record["plan_id"]
    record["plan_id"] = ids[1]
    record["previous"] = {"commit": raw["commit"], "plan_id": ids[0]}
    lockfile.write(lockfile.lock_path(world["fleet"], "webapp"), raw)
    commit_all(world["fleet"], "a lock names two old plans")
    untracked = world["fleet"] / "plans" / "0000000000ff.json"
    untracked.write_text(json.dumps({"plan_id": "0000000000ff", "created_at": "2000-01-01"}))

    gone = applymod.prune_plans(cx_of(world))
    # 61 records: the newest 50 are the real one and ids[11:]; the lock keeps ids[0:2].
    assert gone == [f"plans/{pid}.json" for pid in ids[2:11]]
    kept = git(world["fleet"], "ls-files", "plans").splitlines()
    assert f"plans/{real}.json" in kept
    assert {f"plans/{pid}.json" for pid in ids[:2] + ids[11:]} <= set(kept)
    assert len([k for k in kept if k.endswith(".json")]) == 52
    assert git(world["fleet"], "log", "-1", "--format=%s") == "bay: prune plans (9 files)"
    assert untracked.is_file()  # never touched
    status = git(world["fleet"], "status", "--porcelain", "--", "plans")
    assert status == "?? plans/0000000000ff.json"
    assert applymod.prune_plans(cx_of(world)) == []


def test_plans_prune_refuses_when_a_lock_is_unreadable(
    world: dict[str, Path], box: FakeBox
) -> None:
    do_up(world)
    _fake_records(world, 60)
    commit_all(world["fleet"], "old plans")
    lockfile.lock_path(world["fleet"], "webapp").write_text("{ not json")
    before = git(world["fleet"], "ls-files", "plans")
    with pytest.raises(applymod.PruneRefused, match="projects/webapp/bay.lock cannot be read"):
        applymod.prune_plans(cx_of(world))
    # Nothing pruned: that lock's plans keep their protection.
    assert git(world["fleet"], "ls-files", "plans") == before


TWO_BOX_ENVS = FLEET_TOML.replace(
    '[boxes.box-1]\nenv = "production"\n',
    '[boxes.box-1]\nenv = "production"\n\n[boxes.box-2]\nenv = "edge"\n',
)


def test_move_stops_before_old_box_when_new_box_deploy_fails(
    world: dict[str, Path], box: FakeBox
) -> None:
    from bay_cli.errors import BayError

    (world["fleet"] / "bay.fleet.toml").write_text(TWO_BOX_ENVS)
    (world["fleet"] / "hosts" / "edge").write_text(f"[edge]\n{fake_host('box-2')}\n")
    edge = world["fleet"] / "group_vars" / "edge"
    edge.mkdir()
    shutil.copy2(world["fleet"] / "group_vars" / "production" / "secrets.yml", edge)
    commit_all(world["fleet"], "two box envs")
    _recompile(world, "compile two box envs")  # the entries name their box env now
    edit_app(world, 'needs = ["postgres"]\n', "")
    edit_app(world, VOLUME_MOUNT, "")
    do_up(world)
    edit_app(world, "[deploy.production]\n", '[deploy.production]\nbox = "box-2"\n')
    plan = make(world)
    assert plan["box_env"] == "edge"
    assert plan["moves"][0]["from_box_env"] == "production"

    calls: list[str] = []

    def deployer(cx: Context, target: str, **_: Any) -> None:
        calls.append(target)
        raise BayError(f"the deploy of {target} failed")

    with pytest.raises(applymod.DeployFailed) as failed:
        applymod.up(project(world), planmod.PlanOptions(), force=True, reason="test",
                    deploy=deployer)
    # The new box failed: the old box was never deployed, so it keeps the containers.
    assert calls == ["edge"]
    assert failed.value.result["error"] == "the deploy of edge failed"


def test_plans_prune_takes_the_approval_with_its_record(
    world: dict[str, Path], box: FakeBox
) -> None:
    do_up(world)
    ids = _fake_records(world, 55)
    plans = world["fleet"] / "plans"
    for pid in (ids[0], ids[-1]):
        (plans / f"{pid}.approved").write_text(json.dumps({"plan_id": pid}))
    commit_all(world["fleet"], "old plans")
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    result = do_up(world)
    # 57 records: the two real ones and ids[7:] are the newest 50.
    assert result["pruned"] == sorted(
        [f"plans/{pid}.json" for pid in ids[:7]] + [f"plans/{ids[0]}.approved"]
    )
    tracked = set(git(world["fleet"], "ls-files", "plans").splitlines())
    assert f"plans/{ids[-1]}.approved" in tracked
    assert f"plans/{ids[0]}.approved" not in tracked
    assert git(world["fleet"], "log", "-1", "--format=%s") == "bay: prune plans (8 files)"
    assert git(world["fleet"], "status", "--porcelain") == ""


# ── M117/05: track mode, hold release, code against config ─────────────────


def _build_app(world: dict[str, Path], *, track: str | None = None) -> str:
    """Turn webapp into a project that builds from source. Returns the app commit."""
    text = (world["app"] / "bay.toml").read_text()
    text = text.replace('image = "ghcr.io/acme/webapp:1"\n', "")
    text += '\n[build]\ndockerfile = "Dockerfile"\n'
    if track:
        text = text.replace("[deploy.production]\n", f'[deploy.production]\ntrack = "{track}"\n')
    (world["app"] / "bay.toml").write_text(text)
    sha = commit_all(world["app"], "build from source")
    git(world["app"], "push", "-q", "origin", "main")
    return sha


def _code_deploys(monkeypatch: pytest.MonkeyPatch, box: FakeBox) -> list[Any]:
    """Swap in a deploy that records the code targets bay up passes to the box."""
    seen: list[Any] = []

    def deploy(
        cx: Context,
        box_env: str,
        *,
        config_files_root: Path | None = None,
        code_targets: Any = None,
        **kw: Any,
    ) -> None:
        seen.append(code_targets)
        box.deploy(cx, box_env, config_files_root=config_files_root, **kw)

    monkeypatch.setattr(applymod, "default_deploy", deploy)
    return seen


def _push_code(world: dict[str, Path], text: str, *, push: bool = True) -> str:
    """A code-only commit in the app (bay.toml unchanged). Returns its commit."""
    (world["app"] / "app.txt").write_text(text + "\n")
    sha = commit_all(world["app"], f"code {text}")
    if push:
        git(world["app"], "push", "-q", "origin", "main")
    return sha


def _stamp(box: FakeBox, name: str, commit: str) -> None:
    """What a webhook build does on the box: the receipt names the code it runs."""
    row = box.container(name)
    row["commit"] = commit[:12]
    row["image_ref"] = row["image"]


class _Images:
    """A box's local images for bay_reconcile.codepin: ref -> image id.

    ``labels``: image id -> its labels. ``containers``: container -> the image
    id it runs (none by default: the box runs nothing codepin can read).
    """

    def __init__(
        self,
        ids: dict[str, str],
        *,
        labels: dict[str, dict[str, str]] | None = None,
        containers: dict[str, str] | None = None,
    ) -> None:
        self.ids = dict(ids)
        self.labels = dict(labels or {})
        self.containers = dict(containers or {})

    def image_id(self, ref: str) -> str | None:
        return self.ids.get(ref)

    def pull(self, ref: str) -> bool:
        return False

    def tag(self, source: str, target: str) -> None:
        self.ids[target] = self.ids.get(source, source)

    def commit_tags(self, repo: str) -> list[str]:
        tags = (r.rsplit(":", 1)[1] for r in self.ids if r.startswith(repo + ":"))
        return sorted(t for t in tags if t not in ("latest", "previous"))

    def container_image(self, name: str) -> str | None:
        return self.containers.get(name)

    def image_meta(self, ref: str) -> tuple[dict[str, str], list[str]]:
        image = self.ids.get(ref, ref)
        if image not in self.ids.values() and image not in self.labels:
            return {}, []
        return dict(self.labels.get(image, {})), sorted(
            r for r, i in self.ids.items() if i == image
        )

    def labelled(self, repo: str) -> list[tuple[str, dict[str, str]]]:
        ids = sorted({i for r, i in self.ids.items() if r.rsplit(":", 1)[0] == repo})
        return [(i, dict(self.labels.get(i, {}))) for i in ids]


def test_up_releases_hold_and_retags_latest(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bay_reconcile import codepin, tomlhash

    seen = _code_deploys(monkeypatch, box)
    first = _build_app(world)
    assert do_up(world)["result"] == "ok"
    assert seen[-1] == {"webapp": {"commit": first, "strict": False}}

    def compiled_hash() -> str:
        text = (world["fleet"] / GENERATED_SERVICES).read_text().split("\n", 1)[1]
        return yaml.safe_load(text)["services"]["webapp"]["build"]["bay_toml_hash"]

    assert compiled_hash() == tomlhash.canonical_hash((world["app"] / "bay.toml").read_bytes())

    # A push that changes config: the build side sees another hash and holds.
    held = edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    pushed = tomlhash.canonical_hash(git(world["app"], "show", f"{held}:bay.toml").encode())
    assert pushed != compiled_hash()

    # bay up releases it: pins the commit, compiles its config, asks the box to
    # point :latest at that commit's image.
    up = do_up(world)
    assert up["result"] == "ok" and up["commit"] == held
    assert lock_of(world)["envs"]["production"]["commit"] == held
    assert compiled_hash() == pushed
    assert seen[-1] == {"webapp": {"commit": held, "strict": False}}
    assert up["code_targets"] == seen[-1]

    # The box side of that target: :latest moves to <repo>:<commit12>.
    images = _Images(
        {
            "app/webapp:latest": "sha256:old",
            f"app/webapp:{first[:12]}": "sha256:old",
            f"app/webapp:{held[:12]}": "sha256:new",
        }
    )
    targets = json.dumps(seen[-1])
    spec = json.dumps({"webapp": "app/webapp:latest"})
    assert codepin.main(["--targets", targets, "--images", spec], images=images) == 0
    assert images.ids["app/webapp:latest"] == "sha256:new"
    assert images.ids["app/webapp:previous"] == "sha256:old"

    # track = "pin": the image must be on the box (strict).
    edit_app(world, "[deploy.production]\n", '[deploy.production]\ntrack = "pin"\n')
    pinned = git(world["app"], "rev-parse", "HEAD")
    assert do_up(world)["result"] == "ok"
    assert seen[-1] == {"webapp": {"commit": pinned, "strict": True}}
    services = yaml.safe_load(
        (world["fleet"] / GENERATED_SERVICES).read_text().split("\n", 1)[1]
    )["services"]
    assert services["webapp"]["build"]["track"] == "pin"
    (missing,) = codepin.plan_moves(
        [{"name": "webapp", "image": "app/webapp:latest", "commit": pinned, "strict": True}],
        images,
    )
    assert missing.status == "missing"
    assert missing.available == sorted([first[:12], held[:12]])


def test_plan_prints_code_and_config_commits(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    _code_deploys(monkeypatch, box)
    config = _build_app(world)
    do_up(world)

    # Branch mode: a push deployed new code under the pinned config. Information, not a step.
    code = _push_code(world, "v2")
    _stamp(box, "webapp", code)
    plan = make(world, at=config)
    assert plan["steps"] == [] and plan["verdict"] == "auto"
    line = f"code at {code[:12]}, config pinned at {config[:12]}"
    assert line in plan["notes"]
    assert f"note: {line}" in planmod.render(plan)
    assert plan["code"] == {"keep": ["webapp"]}
    jsonschema.validate(plan, PLAN_SCHEMA)
    _stamp(box, "webapp", config)
    again = make(world, at=config)
    assert "code" not in again
    assert not any(n.startswith("code at") for n in again["notes"])

    # Pin mode: code that is not the pin is a step, kind image, risk safe.
    edit_app(world, "[deploy.production]\n", '[deploy.production]\ntrack = "pin"\n')
    do_up(world)
    pin = lock_of(world)["envs"]["production"]["commit"]
    _stamp(box, "webapp", pin)
    assert make(world)["steps"] == []
    _stamp(box, "webapp", "abcdef0123456789")
    plan = make(world)
    (step,) = plan["steps"]
    assert (step["kind"], step["action"], step["risk"], step["container"]) == (
        "image",
        "update",
        "safe",
        "webapp",
    )
    assert "abcdef012345" in step["reason"] and pin[:12] in step["reason"]
    assert plan["verdict"] == "auto"
    assert not any(n.startswith("code at") for n in plan["notes"])
    jsonschema.validate(plan, PLAN_SCHEMA)


# ── branch mode: bay up moves code only forward ────────────────────────────


def test_branch_mode_up_never_moves_code_backwards(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bay_reconcile import tomlhash

    seen = _code_deploys(monkeypatch, box)
    _build_app(world)
    assert do_up(world)["result"] == "ok"

    # A config commit, then a stale checkout made at it.
    config = edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    stale = world["app"].parent / "stale"
    git(world["app"].parent, "clone", "-q", str(world["remote"]), str(stale))
    # A newer code commit that a push built and deployed. The stale checkout
    # has never seen it; the fleet's repo cache has.
    code = _push_code(world, "v2")
    _stamp(box, "webapp", code)

    proj = planmod.load_project(cx_of(world), "webapp", cwd=stale)
    up = applymod.up(proj, planmod.PlanOptions())
    assert up["result"] == "ok" and up["commit"] == config
    # CONFIG at the pin.
    assert lock_of(world)["envs"]["production"]["commit"] == config
    text = (world["fleet"] / GENERATED_SERVICES).read_text().split("\n", 1)[1]
    built = yaml.safe_load(text)["services"]["webapp"]["build"]
    assert built["bay_toml_hash"] == tomlhash.canonical_hash(
        git(stale, "show", f"{config}:bay.toml").encode()
    )
    # CODE stays: no target for webapp, so :latest is not touched.
    assert not seen[-1] and up["code_targets"] == {}
    plan = planmod.load_saved(cx_of(world), up["plan_id"])
    assert f"code at {code[:12]}, config pinned at {config[:12]}" in plan["notes"]
    assert plan["code"] == {"keep": ["webapp"]}
    assert any(n.startswith("webapp runs code newer than") for n in up["notes"])

    # Pin mode: code follows the pin, backwards included, but only with an approval.
    edit_app(world, "[deploy.production]\n", '[deploy.production]\ntrack = "pin"\n')
    pin = git(world["app"], "rev-parse", "HEAD")
    later = _push_code(world, "v3")
    _stamp(box, "webapp", later)
    with pytest.raises(applymod.Refused, match="no approval"):
        do_up(world, at=pin)
    assert do_up(world, at=pin, force=True, reason="back to the pin")["result"] == "ok"
    assert seen[-1] == {"webapp": {"commit": pin, "strict": True}}


def test_env_plan_keeps_newer_running_code(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S1: a whole-environment bay up from a stale checkout never moves code backwards."""
    seen = _code_deploys(monkeypatch, box)
    _build_app(world)
    assert do_up(world)["result"] == "ok"
    config = edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    stale = world["app"].parent / "stale"
    git(world["app"].parent, "clone", "-q", str(world["remote"]), str(stale))
    code = _push_code(world, "v2")
    _stamp(box, "webapp", code)

    cx = cx_of(world)
    plan = planmod.make_env_plan(cx, planmod.PlanOptions(), cwd=stale)
    assert plan["project"] is None
    assert plan["code"] == {"keep": ["webapp"]}
    assert f"webapp: code at {code[:12]}, config pinned at {config[:12]}" in plan["notes"]
    jsonschema.validate(plan, PLAN_SCHEMA)

    up = applymod.up_env(cx, planmod.PlanOptions(), cwd=stale)
    assert up["result"] == "ok"
    assert lock_of(world)["envs"]["production"]["commit"] == config
    # The running code stays: no code target, :latest is not touched.
    assert up["code_targets"] == {} and not seen[-1]
    assert any(n.startswith("webapp runs code newer than its pin") for n in up["notes"])


def test_branch_mode_up_releases_held_build_forward(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _code_deploys(monkeypatch, box)
    first = _build_app(world)
    # The first deploy: no commit on the box yet, so code moves to the pin.
    assert do_up(world)["result"] == "ok"
    assert seen[-1] == {"webapp": {"commit": first, "strict": False}}

    # A push changed config and was held: the box still runs the older commit.
    _stamp(box, "webapp", first)
    held = edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    plan = make(world)
    assert "code" not in plan and not plan["blockers"]
    assert do_up(world)["result"] == "ok"
    assert seen[-1] == {"webapp": {"commit": held, "strict": False}}

    # The same commit runs: bay up still points :latest at the pin.
    _stamp(box, "webapp", held)
    assert do_up(world)["result"] == "ok"
    assert seen[-1] == {"webapp": {"commit": held, "strict": False}}


def test_branch_mode_up_refuses_when_order_unknown_unless_force_code(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _code_deploys(monkeypatch, box)
    _build_app(world)
    assert do_up(world)["result"] == "ok"
    config = edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    # The box runs a commit that neither the checkout nor the cache knows.
    _stamp(box, "webapp", "fedcba9876543210")
    deploys = len(seen)

    refused = cli(world, "up", "--json")
    assert refused.exit_code == 20, refused.output
    plan = json.loads(refused.stdout)
    message = f"cannot order {config[:12]} and fedcba987654; fetch the repo or pass --force-code"
    assert message in plan["blockers"]
    assert len(seen) == deploys

    # --force-code: a destructive image step, so it needs approval or --force.
    forced = cli(world, "plan", "--force-code", "--json")
    plan = json.loads(forced.stdout)
    assert forced.exit_code == 10 and plan["verdict"] == "approve"
    (step,) = [s for s in plan["steps"] if s["kind"] == "image"]
    assert (step["action"], step["risk"], step["container"]) == (
        "update",
        "destructive",
        "webapp",
    )
    jsonschema.validate(plan, PLAN_SCHEMA)
    assert cli(world, "up", "--force-code", "--json").exit_code == 10
    assert len(seen) == deploys

    done = cli(world, "up", "--force-code", "--force", "--reason", "rebuilt box", "--json")
    assert done.exit_code == 0, done.output
    assert seen[-1] == {"webapp": {"commit": config, "strict": False}}


# ── bay adopt (M117/06) ─────────────────────────────────────────────────────

SHOP_TOML = """\
name = "shop"
fleet = "testfleet"
image = "ghcr.io/acme/shop:1"
port = 8080
health = "none"

[env]
MODE = "one"

[access]
mode = "public"

[[mounts]]
path = "/etc/shop/site.conf"
from = "site.conf"

[[mounts]]
path = "/etc/shop/x.yaml"
from = "deploy/x.yaml"

[[mounts]]
path = "/etc/shop/legacy.conf"
from = "legacy.conf"

[[mounts]]
path = "/etc/shop/rules.yaml"
from = "fleet:shared/rules.yaml"

[deploy.production]
domain = "shop.example.com"
"""

BUILD_SHOP_TOML = """\
name = "shop"
fleet = "testfleet"
port = 8080
health = "none"

[build]
dockerfile = "Dockerfile"

[access]
mode = "public"

[deploy.production]
domain = "shop.example.com"
"""


def _shop(world: dict[str, Path], tmp_path: Path, *, toml: str = SHOP_TOML) -> dict[str, Path]:
    """An in-fleet project ``shop`` that bay up deployed, and its app repo (not adopted yet).

    Its mounts read a file beside the toml, one in a subdirectory, one in the
    old place files/shop/ and one shared fleet file (``fleet:``). The lock
    keeps an adopted container name, which the adopt must not touch.
    """
    fleet = world["fleet"]
    remote = tmp_path / "remotes" / "shop.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    app_repo = tmp_path / "shop"
    git(tmp_path, "clone", "-q", str(remote), str(app_repo))
    (app_repo / "Dockerfile").write_text("FROM scratch\n")
    commit_all(app_repo, "app")
    git(app_repo, "push", "-q", "-u", "origin", "main")

    #: ``@REMOTE@`` in the toml is the app repo's URL (``[build] repo``); the lock then names none.
    declared = "@REMOTE@" in toml
    toml = toml.replace("@REMOTE@", str(remote))
    folder = fleet / "projects" / "shop"
    (folder / "deploy").mkdir(parents=True)
    (folder / "bay.toml").write_text(toml)
    (folder / "site.conf").write_text("site: 1\n")
    (folder / "deploy" / "x.yaml").write_text("x: 1\n")
    (fleet / "files" / "shop").mkdir(parents=True)
    (fleet / "files" / "shop" / "legacy.conf").write_text("legacy: 1\n")
    (fleet / "files" / "shared").mkdir(parents=True)
    (fleet / "files" / "shared" / "rules.yaml").write_text("rules: 1\n")
    lock = lockfile.new_lock("shop", repo=str(remote) if "[build]" in toml and not declared else None)
    lock["envs"] = {"production": {"adopted": {"containers": {"web": "old-shop"}}}}
    lockfile.write(folder / "bay.lock", lock)
    commit_all(fleet, "add shop")
    up = applymod.up(planmod.load_project(cx_of(world), "shop"), planmod.PlanOptions())
    assert up["result"] == "ok", up
    return {"app": app_repo, "remote": remote, "folder": folder}


BUILD_REPO_SHOP_TOML = BUILD_SHOP_TOML.replace(
    'dockerfile = "Dockerfile"\n', '# Where the code lives.\nrepo = "@REMOTE@"\ndockerfile = "Dockerfile"\n'
)


def _adopt(world: dict[str, Path], shop: dict[str, Path], *args: str) -> Any:
    return cli(world, "adopt", "shop", *args, cwd=shop["app"])


def _said(result: Any) -> str:
    try:
        err = result.stderr
    except ValueError:
        err = ""
    return f"{result.output}\n{err}"


def _shop_lock(world: dict[str, Path]) -> dict[str, Any]:
    raw = lockfile.read(lockfile.lock_path(world["fleet"], "shop"))
    assert raw is not None
    return raw


def _body(text: str) -> str:
    from bay_cli import compiler

    return compiler.split_header(text)[1]


def test_adopt_copies_toml_and_files(world: dict[str, Path], tmp_path: Path, box: FakeBox) -> None:
    shop = _shop(world, tmp_path)
    result = _adopt(world, shop)
    assert result.exit_code == 0, _said(result)
    app_repo = shop["app"]
    assert (app_repo / "bay.toml").read_text() == SHOP_TOML
    assert (app_repo / "site.conf").read_text() == "site: 1\n"
    # A subdirectory keeps its place beside the toml.
    assert (app_repo / "deploy" / "x.yaml").read_text() == "x: 1\n"
    # The old place files/shop/<from> moves beside the toml as well.
    assert (app_repo / "legacy.conf").read_text() == "legacy: 1\n"
    # A fleet: mount stays in the fleet.
    assert not (app_repo / "rules.yaml").exists() and not (app_repo / "shared").exists()
    assert (world["fleet"] / "files" / "shared" / "rules.yaml").is_file()
    assert "files/shared/rules.yaml" in git(world["fleet"], "ls-files", "files/shared")


def test_adopt_rewrites_lock_to_repo_form(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    shop = _shop(world, tmp_path)
    before = _shop_lock(world)
    assert before["repo"] is None and before["envs"]["production"]["commit"]
    assert _adopt(world, shop).exit_code == 0
    raw = _shop_lock(world)
    head = git(shop["app"], "rev-parse", "HEAD")
    assert raw["repo"] == str(shop["remote"])
    assert raw["toml_path"] == "bay.toml"
    assert raw["commit"] == head
    record = raw["envs"]["production"]
    assert record["commit"] == head
    assert "previous" not in record
    # The other adopted names and the deploy record stay as they were.
    assert record["adopted"]["containers"] == {"web": "old-shop"}
    for key in ("box", "deployed_at", "result", "plan_id", "last_receipt_sha256"):
        assert record[key] == before["envs"]["production"][key]
    assert not lockfile.problems(raw)


def test_adopt_records_from_fleet_commit(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    shop = _shop(world, tmp_path)
    fleet_head = git(world["fleet"], "rev-parse", "HEAD")
    assert _adopt(world, shop).exit_code == 0
    raw = _shop_lock(world)
    assert raw["envs"]["production"]["adopted"]["from_fleet_commit"] == fleet_head


def test_adopt_clears_fleet_folder_except_lock(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    shop = _shop(world, tmp_path)
    assert _adopt(world, shop).exit_code == 0
    fleet = world["fleet"]
    assert git(fleet, "ls-files", "projects/shop").splitlines() == ["projects/shop/bay.lock"]
    assert sorted(p.name for p in shop["folder"].rglob("*") if p.is_file()) == ["bay.lock"]
    assert git(fleet, "ls-files", "files/shop") == ""
    assert not (fleet / "files" / "shop" / "legacy.conf").exists()
    assert git(fleet, "status", "--porcelain", "--", "projects", "files") == ""


def test_adopt_commits_both_repos_without_push(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    shop = _shop(world, tmp_path)
    remote_before = git(shop["remote"], "rev-parse", "main")
    assert _adopt(world, shop).exit_code == 0
    app_repo, fleet = shop["app"], world["fleet"]
    assert git(app_repo, "log", "-1", "--format=%s") == (
        "chore: add bay.toml (adopted from fleet testfleet)"
    )
    changed = git(app_repo, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert sorted(changed) == ["bay.toml", "deploy/x.yaml", "legacy.conf", "site.conf"]
    assert git(app_repo, "status", "--porcelain") == ""
    # Never pushed: the remote is where it was, and the commit is ahead of it.
    assert git(shop["remote"], "rev-parse", "main") == remote_before
    assert git(app_repo, "rev-list", "--count", "origin/main..HEAD") == "1"
    assert git(fleet, "log", "-1", "--format=%s") == f"bay: adopt shop into {shop['remote']}"
    fleet_changed = git(fleet, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert sorted(fleet_changed) == [
        "files/shop/legacy.conf",
        "projects/shop/bay.lock",
        "projects/shop/bay.toml",
        "projects/shop/deploy/x.yaml",
        "projects/shop/site.conf",
    ]


def test_adopt_prints_plan_hint(world: dict[str, Path], tmp_path: Path, box: FakeBox) -> None:
    shop = _shop(world, tmp_path)
    result = _adopt(world, shop)
    assert result.exit_code == 0, _said(result)
    # rich wraps the hint across lines at narrow widths; collapse whitespace.
    said = " ".join(_said(result).split())
    assert (
        "run bay plan production: expect only bay-webhook recreate steps, "
        "one per box with a webhook receiver (the receiver reloads its config). "
        "Any other step: stop."
    ) in said
    assert "push it after bay up" in said and "Then: `git push`" in said
    assert said.index("`bay up production`") < said.index("`git push`")
    second = _second_in_fleet(world, tmp_path)
    doc = json.loads(cli(world, "adopt", "board", "--json", cwd=second).stdout)
    assert doc["next"] == ["bay plan production", "bay up production", "git push"]
    assert doc["notes"] == [
        "bay plan production: expect only bay-webhook recreate steps, "
        "one per box with a webhook receiver (the receiver reloads its config). "
        "Any other step: stop."
    ]


def _second_in_fleet(world: dict[str, Path], tmp_path: Path) -> Path:
    """A second in-fleet project ``board`` with no lock, and its app checkout."""
    base = tmp_path / "second"
    base.mkdir()
    remote = base / "board.git"
    git(base, "init", "-q", "--bare", str(remote))
    app_repo = base / "board"
    git(base, "clone", "-q", str(remote), str(app_repo))
    (app_repo / "README").write_text("board\n")
    commit_all(app_repo, "app")
    git(app_repo, "push", "-q", "-u", "origin", "main")
    folder = world["fleet"] / "projects" / "board"
    folder.mkdir()
    (folder / "bay.toml").write_text(_toml("board"))
    commit_all(world["fleet"], "add board")
    return app_repo


def test_adopt_check_changes_nothing(world: dict[str, Path], tmp_path: Path, box: FakeBox) -> None:
    shop = _shop(world, tmp_path)
    fleet_head = git(world["fleet"], "rev-parse", "HEAD")
    app_head = git(shop["app"], "rev-parse", "HEAD")
    lock_before = lockfile.lock_path(world["fleet"], "shop").read_bytes()
    result = _adopt(world, shop, "--check", "--json")
    assert result.exit_code == 0, _said(result)
    doc = json.loads(result.stdout)
    assert doc["check"] is True and doc["app_commit"] is None and doc["fleet_commit"] is None
    assert {(f["from"], f["to"]) for f in doc["files"]} == {
        ("projects/shop/bay.toml", "bay.toml"),
        ("projects/shop/site.conf", "site.conf"),
        ("projects/shop/deploy/x.yaml", "deploy/x.yaml"),
        ("files/shop/legacy.conf", "legacy.conf"),
    }
    assert any('"from_fleet_commit"' in line for line in doc["lock_diff"])
    assert any("<the adopt commit>" in line for line in doc["lock_diff"])
    assert git(world["fleet"], "rev-parse", "HEAD") == fleet_head
    assert git(shop["app"], "rev-parse", "HEAD") == app_head
    assert lockfile.lock_path(world["fleet"], "shop").read_bytes() == lock_before
    assert git(world["fleet"], "status", "--porcelain") == ""
    assert git(shop["app"], "status", "--porcelain") == ""
    # The text form prints the same list and says nothing changed.
    said = _said(_adopt(world, shop, "--check"))
    assert "would copy files/shop/legacy.conf -> legacy.conf" in said
    assert "nothing changed" in said
    assert git(world["fleet"], "rev-parse", "HEAD") == fleet_head


def test_adopt_refusals_change_nothing(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    shop = _shop(world, tmp_path)
    fleet, app_repo = world["fleet"], shop["app"]
    heads = [git(fleet, "rev-parse", "HEAD"), git(app_repo, "rev-parse", "HEAD")]

    def refused(text: str, *args: str, name: str = "shop", cwd: Path | None = None) -> None:
        result = cli(world, "adopt", name, *args, cwd=cwd or app_repo)
        assert result.exit_code != 0, _said(result)
        assert text in str(result.exception), str(result.exception)
        assert [git(fleet, "rev-parse", "HEAD"), git(app_repo, "rev-parse", "HEAD")] == heads

    # Not a project of the fleet, or one that already lives in its repo.
    refused("fleet testfleet has no projects/ghost/bay.toml", name="ghost")
    refused("it already lives in its repo", name="webapp")
    # The working directory is no git repo, or has no origin remote.
    plain = tmp_path / "plain"
    plain.mkdir()
    refused("is not a git repo", cwd=plain)
    git(plain, "init", "-q")
    (plain / "README").write_text("x\n")
    commit_all(plain, "x")
    refused("has no origin remote", cwd=plain)
    # A bay.toml is already there.
    (app_repo / "bay.toml").write_text("name = 'x'\n")
    refused("already exists")
    # The app repo has uncommitted changes.
    (app_repo / "bay.toml").unlink()
    (app_repo / "notes.txt").write_text("draft\n")
    refused("has uncommitted changes")
    (app_repo / "notes.txt").unlink()
    # The fleet folder has uncommitted changes.
    site = shop["folder"] / "site.conf"
    site.write_text("site: 2\n")
    refused("projects/shop has uncommitted changes in the fleet")
    site.write_text("site: 1\n")
    # The name in bay.toml is not the folder name.
    toml = shop["folder"] / "bay.toml"
    toml.write_text(SHOP_TOML.replace('name = "shop"', 'name = "store"'))
    heads[0] = commit_all(fleet, "rename by hand")
    refused("name is 'store', not 'shop'")
    # The fleet changed after bay up pinned the project.
    toml.write_text(SHOP_TOML.replace('MODE = "one"', 'MODE = "two"'))
    heads[0] = commit_all(fleet, "undeployed change")
    refused("changed after bay up pinned it")
    # The lock names another repo.
    up = applymod.up(planmod.load_project(cx_of(world), "shop"), planmod.PlanOptions())
    assert up["result"] == "ok"
    raw = _shop_lock(world)
    raw["repo"] = "git@example.com:acme/elsewhere.git"
    lockfile.write(lockfile.lock_path(fleet, "shop"), raw)
    heads[0] = commit_all(fleet, "other repo")
    refused("names repo git@example.com:acme/elsewhere.git, but this checkout's origin is")


def test_adopt_golden_compile_is_byte_identical(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    shop = _shop(world, tmp_path)
    before = _body((world["fleet"] / GENERATED_SERVICES).read_text())
    assert "{{ stack_dir }}/config/shop/deploy/x.yaml:/etc/shop/x.yaml:ro" in before
    assert _adopt(world, shop).exit_code == 0
    git(shop["app"], "push", "-q", "origin", "main")
    cx = cx_of(world)
    with planmod.compiled_fleet(cx, cwd=shop["app"]) as comp:
        assert comp.result is not None, comp.errors
        assert _body(comp.result.text()) == before
        for rel, text in {
            "shop/site.conf": "site: 1\n",
            "shop/deploy/x.yaml": "x: 1\n",
            "shop/legacy.conf": "legacy: 1\n",
            "shared/rules.yaml": "rules: 1\n",
        }.items():
            assert (comp.files_root / rel).read_text() == text
    # The same from anywhere: the fleet's repo cache serves the pushed commit.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    with planmod.compiled_fleet(cx, cwd=elsewhere) as comp:
        assert comp.result is not None, comp.errors
        assert _body(comp.result.text()) == before

    proj = planmod.load_project(cx, "shop", cwd=shop["app"])
    assert proj.in_fleet is False and proj.source == "checkout"
    plan = planmod.make_plan(proj, planmod.PlanOptions())
    assert plan["steps"] == [] and plan["verdict"] == "auto", plan
    assert applymod.show(proj, remote=True)["envs"][0]["status"] == "ok"
    up = applymod.up(proj, planmod.PlanOptions())
    assert up["result"] == "ok"
    assert {c["action"] for c in box.receipts["production"]["containers"]} == {"noop"}
    assert _body((world["fleet"] / GENERATED_SERVICES).read_text()) == before


def test_adopt_build_project_plans_zero_steps(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    from bay_reconcile import tomlhash

    shop = _shop(world, tmp_path, toml=BUILD_SHOP_TOML)
    before = yaml.safe_load(_body((world["fleet"] / GENERATED_SERVICES).read_text()))
    assert "bay_toml_hash" not in before["services"]["old-shop"]["build"]
    assert _adopt(world, shop).exit_code == 0
    git(shop["app"], "push", "-q", "origin", "main")
    proj = planmod.load_project(cx_of(world), "shop", cwd=shop["app"])
    with planmod.compiled_fleet(cx_of(world), cwd=shop["app"]) as comp:
        assert comp.result is not None, comp.errors
        after = yaml.safe_load(_body(comp.result.text()))
    # The toml now lives in the app repo, so the build gains the hold-guard
    # keys. Nothing else changes, and the container hash leaves build out.
    build = after["services"]["old-shop"]["build"]
    assert build.pop("bay_toml_path") == "bay.toml"
    assert build.pop("bay_toml_hash") == tomlhash.canonical_hash(BUILD_SHOP_TOML.encode())
    assert build.pop("bay_build_hash") == tomlhash.section_hash(
        BUILD_SHOP_TOML.encode(), "build"
    )
    build.pop("bay_toml_files", None)
    assert after == before
    plan = planmod.make_plan(proj, planmod.PlanOptions())
    assert plan["steps"] == [] and plan["verdict"] == "auto", plan


def test_in_fleet_build_project_repo_from_toml_adopt(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    """Adopt takes ``[build] repo`` as the lock repo and drops the key from the app repo's toml."""
    shop = _shop(world, tmp_path, toml=BUILD_REPO_SHOP_TOML)
    assert _shop_lock(world)["repo"] is None
    before = yaml.safe_load(_body((world["fleet"] / GENERATED_SERVICES).read_text()))
    assert before["services"]["old-shop"]["build"]["repo"] == str(shop["remote"])
    assert _adopt(world, shop).exit_code == 0, "adopt failed"
    assert _shop_lock(world)["repo"] == str(shop["remote"])
    written = (shop["app"] / "bay.toml").read_text()
    assert "repo =" not in written and "# Where the code lives." in written
    assert 'dockerfile = "Dockerfile"' in written
    git(shop["app"], "push", "-q", "origin", "main")
    with planmod.compiled_fleet(cx_of(world), cwd=shop["app"]) as comp:
        assert comp.result is not None, comp.errors
        after = yaml.safe_load(_body(comp.result.text()))
    # The compiled build repo string does not change.
    assert after["services"]["old-shop"]["build"]["repo"] == str(shop["remote"])


def test_in_fleet_build_project_repo_from_toml_adopt_refuses_other_origin(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    shop = _shop(world, tmp_path, toml=BUILD_REPO_SHOP_TOML)
    git(shop["app"], "remote", "set-url", "origin", "https://example.com/acme/else.git")
    result = _adopt(world, shop)
    assert result.exit_code != 0 and "names [build] repo" in _said(result) + str(result.exception)
    assert _shop_lock(world)["repo"] is None and (shop["folder"] / "bay.toml").is_file()


def test_adopt_refuses_build_repo_that_differs_from_the_lock_repo(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    """``[build] repo`` matches origin but the lock names another repo: refuse, name both."""
    shop = _shop(world, tmp_path, toml=BUILD_REPO_SHOP_TOML)
    raw = _shop_lock(world)
    raw["repo"] = "https://example.com/acme/other.git"
    lockfile.write(lockfile.lock_path(world["fleet"], "shop"), raw)
    commit_all(world["fleet"], "lock names another repo")
    result = _adopt(world, shop)
    said = _said(result) + str(result.exception)
    assert result.exit_code != 0
    assert str(shop["remote"]) in said and "https://example.com/acme/other.git" in said
    assert "[build] repo" in said and "bay.lock" in said
    # Nothing changed: the lock keeps its repo and the fleet folder keeps its toml.
    assert _shop_lock(world)["repo"] == "https://example.com/acme/other.git"
    assert (shop["folder"] / "bay.toml").is_file()
    assert not (shop["app"] / "bay.toml").exists()


def test_up_accepts_unpushed_adopt_commit_without_code_move(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    """B1: adopt, bay up, then git push. The up takes the unpushed adopt commit."""
    shop = _shop(world, tmp_path, toml=BUILD_SHOP_TOML)
    remote_before = git(shop["remote"], "rev-parse", "main")
    assert _adopt(world, shop).exit_code == 0
    adopt_commit = git(shop["app"], "rev-parse", "HEAD")
    record = _shop_lock(world)["envs"]["production"]
    assert record["adopted"]["app_commit"] == adopt_commit

    proj = planmod.load_project(cx_of(world), "shop", cwd=shop["app"])
    plan = planmod.make_plan(proj, planmod.PlanOptions())
    assert plan["steps"] == [] and plan["verdict"] == "auto", plan
    assert any("is the bay adopt commit and not pushed yet" in n for n in plan["notes"])

    seen: list[dict[str, Any]] = []

    def deploy(cx: Context, box_env: str, **kw: Any) -> None:
        seen.append(kw)
        box.deploy(cx, box_env, config_files_root=kw.get("config_files_root"))

    up = applymod.up(proj, planmod.PlanOptions(), deploy=deploy)
    assert up["result"] == "ok" and up["commit"] == adopt_commit
    # No code moves: the running image stays; the box only gets the new
    # rebuild.sh with the hold keys.
    assert up["code_targets"] == {} and "code_targets" not in seen[0]
    build = yaml.safe_load(_body((world["fleet"] / GENERATED_SERVICES).read_text()))[
        "services"
    ]["old-shop"]["build"]
    assert build["bay_toml_path"] == "bay.toml" and build["bay_build_hash"].startswith("sha256:")
    assert git(shop["remote"], "rev-parse", "main") == remote_before, "bay up never pushes it"

    # Another unpushed commit is still refused.
    (shop["app"] / "README").write_text("later\n")
    commit_all(shop["app"], "later")
    later = planmod.load_project(cx_of(world), "shop", cwd=shop["app"])
    with pytest.raises(applymod.Refused, match="push first"):
        applymod.up(later, planmod.PlanOptions())

    # After the push, the next plan is zero steps.
    git(shop["app"], "reset", "-q", "--hard", adopt_commit)
    git(shop["app"], "push", "-q", "origin", "main")
    again = planmod.make_plan(
        planmod.load_project(cx_of(world), "shop", cwd=shop["app"]), planmod.PlanOptions()
    )
    assert again["steps"] == [] and again["verdict"] == "auto", again


def test_up_json_notes_carry_the_adopt_note(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    """The adopt note is in the up result's notes, not only in the log."""
    shop = _shop(world, tmp_path, toml=BUILD_SHOP_TOML)
    assert _adopt(world, shop).exit_code == 0
    adopt_commit = git(shop["app"], "rev-parse", "HEAD")
    proj = planmod.load_project(cx_of(world), "shop", cwd=shop["app"])
    echoed: list[str] = []
    up = applymod.up(
        proj,
        planmod.PlanOptions(),
        deploy=lambda cx, box_env, **kw: box.deploy(
            cx, box_env, config_files_root=kw.get("config_files_root")
        ),
        echo=echoed.append,
    )
    assert up["result"] == "ok"
    want = (
        f"shop: {adopt_commit[:12]} is the bay adopt commit; no code moves, "
        "git push it after this bay up"
    )
    assert want in up["notes"]
    assert f"note: {want}" in echoed


@pytest.mark.parametrize("remote", [True, False, None], ids=["pushed", "unpushed", "unknown"])
def test_adopt_note_only_when_unpushed(
    world: dict[str, Path],
    tmp_path: Path,
    box: FakeBox,
    monkeypatch: pytest.MonkeyPatch,
    remote: bool | None,
) -> None:
    """Gap 29: the adopt notes fire only when the adopt commit is not on the remote.

    ``pushed`` and ``unpushed`` ask the real remote; ``unknown`` stands for a
    remote that cannot be read. In every case bay up takes the commit and
    moves no code.
    """
    shop = _shop(world, tmp_path, toml=BUILD_SHOP_TOML)
    assert _adopt(world, shop).exit_code == 0
    adopt_commit = git(shop["app"], "rev-parse", "HEAD")
    if remote is True:
        git(shop["app"], "push", "-q", "origin", "main")
    if remote is None:
        monkeypatch.setattr(planmod, "commit_on_remote", lambda proj, commit: None)
    proj = planmod.load_project(cx_of(world), "shop", cwd=shop["app"])
    assert planmod.commit_on_remote(proj, adopt_commit) is remote

    plan_note = "is the bay adopt commit and not pushed yet"
    plan = planmod.make_plan(proj, planmod.PlanOptions())
    assert plan["verdict"] == "auto", plan
    assert any(plan_note in n for n in plan["notes"]) is (remote is not True), plan["notes"]
    env_plan = planmod.make_env_plan(
        cx_of(world), planmod.PlanOptions(read_running=False), cwd=shop["app"]
    )
    has_env_note = any(n.startswith("shop: ") and plan_note in n for n in env_plan["notes"])
    assert has_env_note is (remote is not True), env_plan["notes"]

    up = applymod.up(
        proj,
        planmod.PlanOptions(),
        deploy=lambda cx, box_env, **kw: box.deploy(
            cx, box_env, config_files_root=kw.get("config_files_root")
        ),
    )
    assert up["result"] == "ok" and up["commit"] == adopt_commit
    assert up["code_targets"] == {}, "the adopt commit moves no code, pushed or not"
    up_note = (
        f"shop: {adopt_commit[:12]} is the bay adopt commit; no code moves, "
        "git push it after this bay up"
    )
    assert (up_note in up["notes"]) is (remote is not True), up["notes"]
    assert not any("is the bay adopt commit" in n for n in up["notes"] if n != up_note)


def test_adopt_toml_path_monorepo(world: dict[str, Path], tmp_path: Path, box: FakeBox) -> None:
    shop = _shop(world, tmp_path)
    before = _body((world["fleet"] / GENERATED_SERVICES).read_text())
    result = _adopt(world, shop, "--toml-path", "services/shop/bay.toml")
    assert result.exit_code == 0, _said(result)
    base = shop["app"] / "services" / "shop"
    assert (base / "bay.toml").read_text() == SHOP_TOML
    assert (base / "deploy" / "x.yaml").read_text() == "x: 1\n"
    assert (base / "legacy.conf").read_text() == "legacy: 1\n"
    assert not (shop["app"] / "bay.toml").exists()
    assert _shop_lock(world)["toml_path"] == "services/shop/bay.toml"
    git(shop["app"], "push", "-q", "origin", "main")
    with planmod.compiled_fleet(cx_of(world), cwd=shop["app"]) as comp:
        assert comp.result is not None, comp.errors
        assert _body(comp.result.text()) == before
    proj = planmod.load_project(cx_of(world), "shop", cwd=shop["app"])
    assert planmod.make_plan(proj, planmod.PlanOptions())["steps"] == []


def test_rollback_after_adopt_refused(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    shop = _shop(world, tmp_path)
    toml = shop["folder"] / "bay.toml"
    toml.write_text(SHOP_TOML.replace('MODE = "one"', 'MODE = "two"'))
    commit_all(world["fleet"], "shop two")
    up = applymod.up(planmod.load_project(cx_of(world), "shop"), planmod.PlanOptions())
    assert up["result"] == "ok"
    assert _shop_lock(world)["envs"]["production"]["previous"]["commit"]
    assert _adopt(world, shop).exit_code == 0
    git(shop["app"], "push", "-q", "origin", "main")
    fleet_head = git(world["fleet"], "rev-parse", "HEAD")

    result = cli(world, "rollback", cwd=shop["app"])
    assert result.exit_code != 0
    message = str(result.exception)
    assert (
        "bay toml move put the bay.toml in the app repo, so there is no earlier app repo pin "
        "to return to"
    ) in message
    assert git(world["fleet"], "rev-parse", "HEAD") == fleet_head
    # Still refused after a bay up to the same commit: there is no earlier app pin.
    assert cli(world, "up", "--json", cwd=shop["app"]).exit_code == 0
    again = cli(world, "rollback", cwd=shop["app"])
    assert "there is no earlier app repo pin to return to" in str(again.exception)


def test_up_at_commit(world: dict[str, Path], tmp_path: Path, box: FakeBox) -> None:
    path = _in_fleet(world)
    first = git(world["fleet"], "log", "-1", "--format=%H", "--", "projects/status")
    _edit_in_fleet(path, world, 'MODE = "one"', 'MODE = "two"')
    anywhere = tmp_path / "anywhere"
    anywhere.mkdir()
    result = cli(world, "up", "--project", "status", "--at", first[:12], "--json", cwd=anywhere)
    assert result.exit_code == 0, _said(result)
    raw = lockfile.read(lockfile.lock_path(world["fleet"], "status"))
    assert raw is not None
    assert raw["commit"] == first and raw["envs"]["production"]["commit"] == first
    assert "MODE: one" in (world["fleet"] / GENERATED_SERVICES).read_text()


# ── bay remove (M117/08) ────────────────────────────────────────────────────


def _remove_json(world: dict[str, Path], *args: str, cwd: Path | None = None) -> tuple[Any, dict]:
    result = cli(world, "remove", *args, "--json", cwd=cwd)
    return result, json.loads(result.stdout)


def _approve_and_up(
    world: dict[str, Path], plan: dict[str, Any], *, cwd: Path | None = None
) -> Any:
    ok = cli(world, "approve", plan["plan_id"], "--reason", "the project is retired", cwd=cwd)
    assert ok.exit_code == 0, ok.output
    return cli(world, "up", plan["env"], "--plan-id", plan["plan_id"], "--json", cwd=cwd)


def test_remove_plan_names_containers_volumes_database(
    world: dict[str, Path], box: FakeBox
) -> None:
    do_up(world)
    result, plan = _remove_json(world, "webapp")
    assert result.exit_code == 10, result.output
    assert plan["verdict"] == "approve" and plan["project"] == "webapp"
    jsonschema.validate(plan, PLAN_SCHEMA)
    assert [(s["kind"], s["container"], s["action"], s["risk"]) for s in plan["steps"]] == [
        ("container", "webapp", "remove", "destructive")
    ]
    reason = plan["steps"][0]["reason"]
    # The step names the container, the volume (as the box names it) and the database.
    assert reason == (
        "webapp leaves production: the container on box box-1 is removed; "
        "volume testfleet_webapp-data and database webapp (role webapp) in postgres stay"
    )
    rm = plan["remove"]
    assert rm["scope"] == "project"
    assert rm["envs"] == [
        {"env": "production", "box": "box-1", "box_env": "production", "containers": ["webapp"]}
    ]
    assert rm["volumes"] == [{"env": "production", "box": "box-1", "name": "testfleet_webapp-data"}]
    assert rm["databases"] == [
        {"env": "production", "box": "box-1", "resource": "postgres", "name": "webapp",
         "role": "webapp"}
    ]
    # The plan is saved like any plan, and a plan made twice has the same id.
    assert (world["fleet"] / "plans" / f"{plan['plan_id']}.json").is_file()
    assert _remove_json(world, "webapp")[1]["plan_id"] == plan["plan_id"]
    # The human form lists what stays.
    text = cli(world, "remove", "webapp").output
    assert "stays: volume testfleet_webapp-data on box box-1" in text
    assert f"bay up production --plan-id {plan['plan_id']}" in text


def test_remove_of_a_project_with_a_volume_owner_is_not_blocked(
    world: dict[str, Path], box: FakeBox
) -> None:
    """The owner entry leaves with the project: no extra step, the remove plan stays as it is."""
    edit_app(world, 'volume = "data"\n', 'volume = "data"\nowner = "1000"\n')
    do_up(world)
    result, plan = _remove_json(world, "webapp")
    assert result.exit_code == 10, result.output
    assert plan["blockers"] == []
    assert [(s["kind"], s["container"], s["action"]) for s in plan["steps"]] == [
        ("container", "webapp", "remove")
    ]


def test_remove_step_reason_grammar_singular_and_plural() -> None:
    from bay_cli import remove as removemod

    db = {"name": "shop", "role": "shop", "resource": "postgres"}
    assert removemod._stays(["a"], []) == "volume a stays"
    assert removemod._stays(["a", "b"], []) == "volumes a, b stay"
    assert removemod._stays([], [db]) == "database shop (role shop) in postgres stays"
    assert removemod._stays([], [db, {**db, "name": "x", "role": "x"}]) == (
        "databases shop (role shop) in postgres, x (role x) in postgres stay"
    )
    assert removemod._stays(["a"], [db]) == "volume a and database shop (role shop) in postgres stay"
    assert removemod._stays([], []) == ""


def test_remove_plan_box_check_default_matches_plan(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    do_up(world)
    seen: list[Path] = []

    def check(
        cx: Context, box_env: str, services_file: Path, **_kw: Any
    ) -> list[dict[str, Any]] | None:
        seen.append(services_file)
        text = services_file.read_text()
        assert "webapp" not in yaml.safe_load(text.split("\n", 1)[1]).get("services", {})
        return _box_report(("webapp", "remove", ["orphan: a managed container"]))

    monkeypatch.setattr(planmod, "default_box_check", check)
    # Default: bay plan and bay remove both leave the box alone.
    assert planmod.make_plan(project(world), planmod.PlanOptions())["box_checked"] is False
    _, plain = _remove_json(world, "webapp")
    assert plain["box_checked"] is False and plain["box_prediction"]["checked"] is False
    assert any("pass --remote" in n for n in plain["notes"])
    assert seen == []
    # --remote: the box is asked, and the remove step carries its prediction.
    result = cli(world, "remove", "webapp", "--remote", "--json")
    assert result.stdout, repr(result.output) + repr(result.exception)
    plan = json.loads(result.stdout)
    assert result.exit_code == 10, result.output
    jsonschema.validate(plan, PLAN_SCHEMA)
    assert plan["box_checked"] is True and plan["box_prediction"]["checked"] is True
    assert len(seen) == 1
    step = plan["steps"][0]
    assert (step["container"], step["action"], step["source"]) == ("webapp", "remove", "box")
    assert "box box-1 predicts remove: orphan: a managed container" in step["reason"]
    # Checking the saved plan again keeps the box check.
    again = cli(world, "plan", "--plan-id", plan["plan_id"], "--json")
    assert json.loads(again.stdout)["box_checked"] is True
    # The box does not predict the remove: the step stays, a note says so.
    monkeypatch.setattr(
        planmod, "default_box_check", lambda *_a, **_k: _box_report(("other", "noop", []))
    )
    _, quiet = _remove_json(world, "webapp", "--remote")
    assert quiet["box_checked"] is True
    assert quiet["steps"][0]["action"] == "remove"
    assert any("does not predict a remove for webapp" in n for n in quiet["notes"])


def test_remove_deletes_lock_after_receipt(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    do_up(world)
    _, plan = _remove_json(world, "webapp")
    # No approval: bay up refuses, and nothing changes.
    refused = cli(world, "up", "production", "--plan-id", plan["plan_id"], "--json")
    assert refused.exit_code == 10
    assert lockfile.lock_path(world["fleet"], "webapp").is_file()

    # The box still runs the container after the deploy: the lock stays, marked failed.
    real = box.deploy

    def stubborn(cx: Context, box_env: str, **kw: Any) -> None:
        real(cx, box_env, **kw)
        box.receipts[box_env]["containers"].append(
            {"name": "webapp", "image": "x", "config_hash": "h", "action": "noop", "healthy": True}
        )

    monkeypatch.setattr(applymod, "default_deploy", stubborn)
    failed = _approve_and_up(world, plan)
    assert failed.exit_code == 1, failed.output
    doc = json.loads(failed.stdout)
    assert doc["result"] == "failed" and "still runs webapp" in doc["unconfirmed"]["production"]
    raw = lock_of(world)
    assert raw["envs"]["production"]["result"] == "failed"
    assert raw["envs"]["production"]["plan_id"] == plan["plan_id"]
    services = (world["fleet"] / GENERATED_SERVICES).read_text()
    assert "webapp:" not in services  # compiled without it

    # Run bay remove again: the receipt still names the container, so the step is there.
    monkeypatch.setattr(applymod, "default_deploy", real)
    _, again = _remove_json(world, "webapp")
    assert [s["container"] for s in again["steps"]] == ["webapp"]
    done = _approve_and_up(world, again)
    assert done.exit_code == 0, done.output
    doc = json.loads(done.stdout)
    assert doc["result"] == "ok" and doc["confirmed"] == ["production"] and doc["lock_removed"]
    assert not lockfile.lock_path(world["fleet"], "webapp").exists()
    assert not (world["fleet"] / "projects" / "webapp").exists()
    assert git(world["fleet"], "ls-files", "projects/webapp") == ""
    msgs = git(world["fleet"], "log", "--format=%s", "-4").splitlines()
    assert "bay: remove webapp: the receipt confirms it" in msgs
    assert any(m.startswith("bay: remove webapp (plan ") for m in msgs)
    # The plan record of the remove is committed with its destructive steps.
    tracked = git(world["fleet"], "ls-files", "plans")
    assert f"{again['plan_id']}.json" in tracked
    assert "destructive" in (world["fleet"] / "plans" / f"{again['plan_id']}.json").read_text()


def test_remove_keeps_data_and_prints_cleanup_lines(world: dict[str, Path], box: FakeBox) -> None:
    do_up(world)
    _, plan = _remove_json(world, "webapp")
    assert plan["remove"]["cleanup"] == [
        "box box-1: docker volume rm testfleet_webapp-data",
        "box box-1, resource postgres: DROP DATABASE webapp; DROP ROLE webapp;",
    ]
    assert any("Bay never deletes data" in n for n in plan["notes"])
    cli(world, "approve", plan["plan_id"], "--reason", "retired")
    deploys = len(box.deploys)
    result = cli(world, "up", "production", "--plan-id", plan["plan_id"])
    assert result.exit_code == 0, result.output
    out = result.output
    assert "run by hand when you are sure" in out
    assert "docker volume rm testfleet_webapp-data" in out
    assert "DROP DATABASE webapp; DROP ROLE webapp;" in out
    # One deploy, and it only stopped the container: the shared postgres stays.
    assert len(box.deploys) == deploys + 1
    names = [c["name"] for c in box.receipts["production"]["containers"]]
    assert "postgres" in names and "webapp" not in names
    services = yaml.safe_load((world["fleet"] / GENERATED_SERVICES).read_text().split("\n", 1)[1])
    assert "postgres" in services["accessories"]


def test_remove_single_env(world: dict[str, Path], box: FakeBox) -> None:
    secrets = world["fleet"] / "group_vars" / "production" / "secrets.yml"
    data = yaml.safe_load(secrets.read_text())
    data["secrets"].update(
        {"WEBAPP_STAGING_SESSION_SECRET": SENTINEL, "WEBAPP_STAGING_POSTGRES_PASSWORD": SENTINEL}
    )
    secrets.write_text(yaml.safe_dump(data))
    commit_all(world["fleet"], "staging secrets")
    staging = '\n[deploy.staging]\ndomain = "webapp-staging.example.com"\n'
    edit_app(world, '[deploy.production]\ndomain = "webapp.example.com"\n',
             '[deploy.production]\ndomain = "webapp.example.com"\n' + staging)
    do_up(world)
    do_up(world, env="staging")
    assert set(lock_of(world)["envs"]) == {"production", "staging"}

    # Blocked while bay.toml still has [deploy.staging].
    result, plan = _remove_json(world, "webapp", "--env", "staging")
    assert result.exit_code == 20
    assert any("still has [deploy.staging]" in b for b in plan["blockers"])

    without = edit_app(world, staging, "\n")
    result, plan = _remove_json(world, "webapp", "--env", "staging")
    assert result.exit_code == 10, plan["blockers"]
    jsonschema.validate(plan, PLAN_SCHEMA)
    assert [s["container"] for s in plan["steps"]] == ["webapp-staging"]
    assert plan["remove"]["scope"] == "env" and plan["remove"]["commit"] == without
    assert plan["remove"]["cleanup"] == [
        "box box-1: docker volume rm testfleet_webapp-staging-data",
        "box box-1, resource postgres: DROP DATABASE webapp_staging; DROP ROLE webapp_staging;",
    ]
    done = _approve_and_up(world, plan)
    assert done.exit_code == 0, done.output
    doc = json.loads(done.stdout)
    assert doc["confirmed"] == ["staging"] and not doc["lock_removed"]
    raw = lock_of(world)
    assert set(raw["envs"]) == {"production"} and raw["commit"] == without
    services = (world["fleet"] / GENERATED_SERVICES).read_text()
    assert "webapp-staging:" not in services and "\n  webapp:" in services
    names = [c["name"] for c in box.receipts["production"]["containers"]]
    assert "webapp" in names and "webapp-staging" not in names
    # The production env did not move: the next plan has nothing to do.
    assert make(world)["steps"] == []


def test_remove_blocked_when_another_project_needs_it(
    world: dict[str, Path], box: FakeBox
) -> None:
    edit_app(world, 'port = 3000\n', 'port = 3000\npublish = true\n')
    do_up(world)
    path = world["fleet"] / "projects" / "status" / "bay.toml"
    path.parent.mkdir()
    path.write_text(STATUS_TOML.replace('port = 8080\n', 'port = 8080\nneeds = ["webapp"]\n'))
    commit_all(world["fleet"], "status needs webapp")
    result, plan = _remove_json(world, "webapp")
    assert result.exit_code == 20
    assert any(b.startswith("status needs webapp") for b in plan["blockers"])


def test_remove_in_fleet_project_removes_its_folder(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    do_up(world)
    path = _in_fleet(world)
    (path.parent / "notes.txt").write_text("kept in git history only\n")
    commit_all(world["fleet"], "status notes")
    anywhere = tmp_path / "anywhere"
    anywhere.mkdir()
    assert cli(world, "up", "--project", "status", "--json", cwd=anywhere).exit_code == 0

    result, plan = _remove_json(world, "status", cwd=anywhere)
    assert result.exit_code == 10, plan["blockers"]
    assert plan["remove"]["in_fleet"] is True
    assert plan["remove"]["volumes"] == [] and plan["remove"]["databases"] == []
    done = _approve_and_up(world, plan, cwd=anywhere)
    assert done.exit_code == 0, done.output
    doc = json.loads(done.stdout)
    assert sorted(doc["removed_files"]) == [
        "projects/status/bay.lock", "projects/status/bay.toml", "projects/status/notes.txt"
    ]
    assert not (world["fleet"] / "projects" / "status").exists()
    assert "status:" not in (world["fleet"] / GENERATED_SERVICES).read_text()
    # webapp is untouched, and its plan is still empty.
    assert make(world)["steps"] == []


def test_remove_refuses_rig_and_resources(world: dict[str, Path], box: FakeBox) -> None:
    resource = cli(world, "remove", "postgres")
    assert resource.exit_code != 0
    assert "shared resource" in str(resource.exception)
    rig = cli(world, "remove", "traefik", "--json")
    assert rig.exit_code != 0
    assert "Bay runs on every box itself" in json.loads(rig.stdout)["error"]
    assert not list((world["fleet"] / "plans").glob("*.json")) if (
        world["fleet"] / "plans"
    ).exists() else True


def test_up_plan_id_survives_lock_migration(world: dict[str, Path], box: FakeBox) -> None:
    """A plan saved while the lock move was pending still applies: the move is not an input."""
    do_up(world)
    fleet = _flat_fleet(world)
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    saved = make(world)
    planmod.save(cx_of(world), saved)
    assert saved["verdict"] == "auto"
    before = git(fleet, "rev-parse", "HEAD")
    assert saved["fleet"]["commit"] == before

    up = do_up(world, plan_id=saved["plan_id"])
    assert up["result"] == "ok", up
    assert up["plan_id"] == saved["plan_id"]
    record = json.loads((fleet / "plans" / f"{saved['plan_id']}.json").read_text())
    assert planmod.MIGRATION_NOTE in record["notes"]
    assert record["fleet"]["commit"] == before
    assert up["notes"][0].startswith("fleet layout: moved projects/webapp.lock")
    log = git(fleet, "log", "--format=%s", f"{before}..HEAD").splitlines()
    assert "bay: move locks into project folders" in log
    assert (fleet / "projects" / "webapp" / "bay.lock").is_file()

    # Through the CLI as well: exit 0, not 30.
    _flat_fleet(world)
    edit_app(world, 'LOG_LEVEL = "debug"', 'LOG_LEVEL = "info"')
    again = json.loads(cli(world, "plan", "--json").stdout)
    result = cli(world, "up", "--plan-id", again["plan_id"], "--json")
    assert result.exit_code == 0, result.output


def test_up_plan_id_still_stale_after_another_fleet_change(
    world: dict[str, Path], box: FakeBox
) -> None:
    do_up(world)
    fleet = _flat_fleet(world)
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    saved = make(world)
    planmod.save(cx_of(world), saved)
    (fleet / "note.txt").write_text("another change\n")
    commit_all(fleet, "an unrelated fleet change")
    with pytest.raises(applymod.Refused) as info:
        do_up(world, plan_id=saved["plan_id"])
    assert info.value.exit_code == 30


def _migration_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "migration-repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / "projects").mkdir()
    (repo / "projects" / "webapp.lock").write_text('{"lock_version": 1}\n')
    (repo / "bay.fleet.toml").write_text('name = "example"\n\n[boxes.one]\nhost = "192.0.2.1"\n')
    commit_all(repo, "a 2.0 fleet")
    return repo, git(repo, "rev-parse", "HEAD")


def test_migration_only_diff_detects_renames_and_format_line(tmp_path: Path) -> None:
    from bay_cli import layout

    repo, old = _migration_repo(tmp_path)
    assert layout.migrate(repo).commit is not None
    new = git(repo, "rev-parse", "HEAD")
    assert layout.is_migration_only_diff(repo, old, new) is True
    assert layout.is_migration_only_diff(repo, old, old) is False
    assert layout.is_migration_only_diff(repo, new, old) is False  # not an ancestor
    assert layout.is_migration_only_diff(repo, "0" * 40, new) is False

    # A rename alone (format already set) counts too.
    repo2, old2 = _migration_repo(tmp_path / "two")
    (repo2 / "projects" / "webapp").mkdir()
    git(repo2, "mv", "projects/webapp.lock", "projects/webapp/bay.lock")
    commit_all(repo2, "move only")
    assert layout.is_migration_only_diff(repo2, old2, git(repo2, "rev-parse", "HEAD")) is True


def test_migration_only_diff_rejects_other_changes(tmp_path: Path) -> None:
    from bay_cli import layout

    # Another file changed on top of the migration.
    repo, old = _migration_repo(tmp_path / "a")
    layout.migrate(repo)
    (repo / "note.txt").write_text("x\n")
    commit_all(repo, "another file")
    assert layout.is_migration_only_diff(repo, old, git(repo, "rev-parse", "HEAD")) is False

    # bay.fleet.toml changed beyond the format line.
    repo, old = _migration_repo(tmp_path / "b")
    layout.migrate(repo)
    toml = repo / "bay.fleet.toml"
    toml.write_text(toml.read_text().replace("192.0.2.1", "192.0.2.2"))
    commit_all(repo, "a box moved")
    assert layout.is_migration_only_diff(repo, old, git(repo, "rev-parse", "HEAD")) is False

    # The lock content changed while it moved.
    repo, old = _migration_repo(tmp_path / "c")
    (repo / "projects" / "webapp").mkdir()
    git(repo, "mv", "projects/webapp.lock", "projects/webapp/bay.lock")
    (repo / "projects" / "webapp" / "bay.lock").write_text('{"lock_version": 2}\n')
    commit_all(repo, "move and edit")
    assert layout.is_migration_only_diff(repo, old, git(repo, "rev-parse", "HEAD")) is False

    # A lock moved to another project's folder.
    repo, old = _migration_repo(tmp_path / "d")
    (repo / "projects" / "other").mkdir()
    git(repo, "mv", "projects/webapp.lock", "projects/other/bay.lock")
    commit_all(repo, "wrong target")
    assert layout.is_migration_only_diff(repo, old, git(repo, "rev-parse", "HEAD")) is False


# ── M118/01: plan, show and rollback tell the truth ───────────────────────


def test_plan_shows_code_step_for_held_push(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gap 15: the box runs code older than WANTED, so bay up moves it: one step, safe."""
    _code_deploys(monkeypatch, box)
    first = _build_app(world)
    assert do_up(world)["result"] == "ok"
    _stamp(box, "webapp", first)
    assert make(world)["steps"] == []

    # A push the box has not deployed (held, or not built yet).
    wanted = _push_code(world, "v2")
    plan = make(world)
    (step,) = plan["steps"]
    assert (step["kind"], step["action"], step["risk"], step["container"], step["source"]) == (
        "image",
        "update",
        "safe",
        "webapp",
        "box",
    )
    assert step["reason"] == (
        f"the box runs code {first[:12]}; bay up deploys {wanted[:12]} (a held build, or a "
        f"build not deployed yet); with no image for {wanted[:12]} on the box, :latest stays"
    )
    assert plan["verdict"] == "auto" and plan["exit_code"] == 0
    assert "code" not in plan  # nothing kept: bay up moves the code
    jsonschema.validate(plan, PLAN_SCHEMA)
    # The whole-environment plan says the same.
    env_plan = planmod.make_env_plan(cx_of(world), planmod.PlanOptions(), cwd=world["fleet"])
    assert [s["kind"] for s in env_plan["steps"]] == ["image"]

    # The box runs WANTED: the same commit, no step.
    _stamp(box, "webapp", wanted)
    assert make(world)["steps"] == []


def test_plan_note_names_held_commit(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gap 15: the note names WANTED (the held commit), not only the running code."""
    _code_deploys(monkeypatch, box)
    pin = _build_app(world)
    assert do_up(world)["result"] == "ok"
    running = _push_code(world, "v2")
    _stamp(box, "webapp", running)  # a push deployed it
    held = _push_code(world, "v3")  # a push the box held
    plan = make(world)
    line = f"code at {running[:12]}, config pinned at {pin[:12]}, WANTED {held[:12]}"
    assert line in plan["notes"]
    assert f"note: {line}" in planmod.render(plan)
    # When the box runs WANTED, the note has no WANTED part.
    _stamp(box, "webapp", held)
    notes = make(world)["notes"]
    assert f"code at {held[:12]}, config pinned at {pin[:12]}" in notes
    assert not any("WANTED" in n for n in notes)


def test_show_prints_running_commit(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gap 16: RUNNING names the code of each build container, `code ?` when unknown."""
    _code_deploys(monkeypatch, box)
    first = _build_app(world)
    assert do_up(world)["result"] == "ok"
    shown = json.loads(cli(world, "show", "--json").stdout)
    assert shown["envs"][0]["running"]["code"] == {"webapp": None}
    assert "webapp code ?" in applymod.render_show(shown)

    _stamp(box, "webapp", first)
    result = cli(world, "show", "--json")
    assert result.exit_code == 0, result.output
    shown = json.loads(result.stdout)
    run = shown["envs"][0]["running"]
    assert run["code"] == {"webapp": first[:12]}
    (container,) = [c for b in run["boxes"] for c in b["containers"] if c["name"] == "webapp"]
    assert container["commit"] == first[:12]
    text = cli(world, "show").output
    (line,) = [ln for ln in text.splitlines() if " pinned " in ln and "RUNNING" in ln]
    assert f"webapp code {first[:12]}" in line
    assert re.search(r"code [0-9a-f?]", line)
    # An image-only container carries no code: no `code` part for it.
    assert "postgres code" not in line
    assert run["code_source"] == {"webapp": "label"}
    assert "(tag)" not in line

    # M120/03: no commit label, but the image has exactly one commit tag.
    box.container("webapp")["commit_source"] = "tag"
    shown = json.loads(cli(world, "show", "--json").stdout)
    assert shown["envs"][0]["running"]["code_source"] == {"webapp": "tag"}
    assert f"webapp code {first[:12]} (tag)" in applymod.render_show(shown)

    # 2.5.0 review: a config-only push added a second own commit tag, so the
    # receipt names no single commit. The pin among `commit_tags` still reads
    # as the pin, in show and in plan.
    assert lock_of(world)["envs"]["production"]["commit"] == first
    row = box.container("webapp")
    row.update(commit=None, commit_source=None, commit_tags=sorted(["0123456789ab", first[:12]]))
    shown = json.loads(cli(world, "show", "--json").stdout)
    run = shown["envs"][0]["running"]
    assert (run["code"], run["code_source"]) == ({"webapp": first[:12]}, {"webapp": "tag"})
    assert f"webapp code {first[:12]} (tag)" in applymod.render_show(shown)
    assert not any(n.startswith("code of webapp") for n in make(world)["notes"])
    # Two own tags without the pin: unknown.
    row["commit_tags"] = ["0123456789ab", "111111111111"]
    shown = json.loads(cli(world, "show", "--json").stdout)
    assert shown["envs"][0]["running"]["code"] == {"webapp": None}
    assert "webapp code ?" in applymod.render_show(shown)
    assert any(n.startswith("code of webapp") for n in make(world)["notes"])


def test_show_ahead_when_box_runs_wanted(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gap 16: a settings push is `behind` while the box runs the pin, `ahead` once it runs WANTED.

    Since 2.27.0 a push of code only is `building`, then `ok` (tests/test_same_settings.py).
    """
    _code_deploys(monkeypatch, box)
    pin = _build_app(world)
    assert do_up(world)["result"] == "ok"
    _stamp(box, "webapp", pin)
    assert json.loads(cli(world, "show", "--json").stdout)["envs"][0]["status"] == "ok"

    wanted = edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    row = json.loads(cli(world, "show", "--json").stdout)["envs"][0]
    assert row["status"] == "behind"
    assert row["reason"].startswith("a settings change waits for bay up")

    _stamp(box, "webapp", wanted)
    row = json.loads(cli(world, "show", "--json").stdout)["envs"][0]
    assert row["status"] == "ahead", row["reason"]
    assert row["reason"] == (
        f"the box runs {wanted[:12]} (a push deployed it); the settings at {wanted[:12]} "
        f"differ from the pinned ones ({pin[:12]}): run bay plan"
    )
    assert "ahead" in applymod.STATUS_WORDS
    # bay up pins it: ok again.
    assert do_up(world)["result"] == "ok"
    _stamp(box, "webapp", wanted)
    assert json.loads(cli(world, "show", "--json").stdout)["envs"][0]["status"] == "ok"


def test_show_in_fleet_behind_reason(world: dict[str, Path], box: FakeBox) -> None:
    """An in-fleet project: WANTED is a fleet commit, so the reason names no running code."""
    path = _in_fleet(world)
    up = cli(world, "up", "--project", "status", "--json", cwd=world["fleet"])
    assert up.exit_code == 0, up.output
    raw = lockfile.read(lockfile.lock_path(world["fleet"], "status"))
    assert raw is not None
    pin = raw["commit"]
    path.write_text(path.read_text().replace('MODE = "one"', 'MODE = "two"'))
    wanted = commit_all(world["fleet"], "status two")
    row = json.loads(cli(world, "show", "status", "--json", cwd=world["fleet"]).stdout)["envs"][0]
    assert row["status"] == "behind"
    assert row["reason"] == (
        f"a settings change waits for bay up: bay.toml (or a file it mounts) at {wanted[:12]} "
        f"differs from the pin {pin[:12]}: run bay plan"
    )
    assert "does not run it yet" not in row["reason"]


def _failing_deploy(
    box: FakeBox, failed: set[str], seen: list[Any] | None = None
) -> Any:
    """A deploy whose receipt marks ``failed`` containers as failed actions, then fails."""

    def deploy(
        cx: Context,
        box_env: str,
        *,
        config_files_root: Path | None = None,
        code_targets: Any = None,
        **kw: Any,
    ) -> None:
        if seen is not None:
            seen.append(code_targets)
        box.fail = True
        try:
            box.deploy(cx, box_env, config_files_root=config_files_root, **kw)
        finally:
            box.fail = False
            for c in box.receipts[box_env]["containers"]:
                c["failed"] = c["name"] in failed

    return deploy


def test_first_image_failure_exit_40(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gap 13: the expected first-image failure exits 40 and names the way out."""
    asked: list[str] = []
    tags: dict[str, list[str]] = {"box-1": []}

    def lister(cx: Context, box_env: str, repo: str) -> dict[str, list[str]]:
        asked.append(repo)
        return dict(tags)

    monkeypatch.setattr(applymod, "default_image_tags", lister)
    monkeypatch.setattr(applymod, "default_deploy", _failing_deploy(box, {"webapp"}))
    commit = _build_app(world)

    result = cli(world, "up", "--json")
    assert result.exit_code == 40, result.output
    doc = json.loads(result.stdout)
    assert doc["result"] == "failed" and doc["first_image"] == ["webapp"]
    # Since 2.27.0 bay up asked the box to build it (the fallback note says so).
    message = (
        f"first deploy of webapp: the box has no image for {commit[:12]} yet. bay up asked "
        "for the first image of webapp, and no image came out. A local build skips it when "
        "the git host refuses the deploy key: the deploy output shows the key. Add it as a "
        "read-only deploy key of the repo (or fix what the output names), then run bay up "
        "again: it builds the first image again."
    )
    assert message in doc["notes"]
    # The receipt names no image for a build container here: the box's build tag.
    assert asked == ["argo-testfleet-webapp"]  # kept-argo: live build tag on boxes
    # The lock and the receipt behave as before: pin kept, result failed, HALF.
    assert lock_of(world)["envs"]["production"]["result"] == "failed"
    shown = json.loads(cli(world, "show", "--json").stdout)
    assert shown["envs"][0]["status"] == "HALF"

    # The text form says it too.
    said = cli(world, "up")
    assert said.exit_code == 40
    assert "deploy key" in said.output and "run bay up again" in said.output

    # Another failed action as well: exit 1.
    monkeypatch.setattr(
        applymod, "default_deploy", _failing_deploy(box, {"webapp", "postgres"})
    )
    other = cli(world, "up", "--json")
    assert other.exit_code == 1, other.output
    assert json.loads(other.stdout)["first_image"] == ["webapp"]

    # The box has an image (:latest): not a first image, exit 1.
    monkeypatch.setattr(applymod, "default_deploy", _failing_deploy(box, {"webapp"}))
    tags["box-1"] = ["latest"]
    has_image = cli(world, "up", "--json")
    assert has_image.exit_code == 1
    assert json.loads(has_image.stdout)["first_image"] == []

    # The container ran code before: not a first image either.
    tags["box-1"] = []
    assert "commit" not in box.container("webapp")
    _stamp(box, "webapp", commit)
    ran = cli(world, "up", "--json")
    assert ran.exit_code == 1
    assert json.loads(ran.stdout)["first_image"] == []


def test_rollback_code_target_from_lock(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gap 14: plain rollback takes its code target from the lock, not <env>.prev.json."""
    seen = _code_deploys(monkeypatch, box)
    good = _build_app(world)
    assert do_up(world)["result"] == "ok"
    _stamp(box, "webapp", good)
    box.container("webapp")["image"] = f"app/webapp:{good[:12]}"

    # The bad bay up: the lock records what ran before it.
    bad = edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    assert do_up(world)["result"] == "ok"
    previous = lock_of(world)["envs"]["production"]["previous"]
    assert previous["commit"] == good
    assert previous["containers"] == {
        "webapp": {"commit": good[:12], "image": f"app/webapp:{good[:12]}"}
    }
    _stamp(box, "webapp", bad)

    # A second bay up that changes nothing: the box would rotate <env>.prev.json
    # to the bad state; the lock's previous does not move.
    assert do_up(world)["result"] == "ok"
    assert lock_of(world)["envs"]["production"]["previous"] == previous
    _stamp(box, "webapp", bad)  # the fake deploy rewrote the row; the box still runs bad

    # Since 2.28.0 plain rollback asks the box for the target image first, and
    # the receipt row names the image it runs (a real receipt always does).
    box.container("webapp")["image"] = f"app/webapp:{bad[:12]}"
    monkeypatch.setattr(
        applymod,
        "default_tag_lister",
        lambda cx, box_env, repo: {"box-1": sorted([good[:12], bad[:12]])},
    )
    result = cli(world, "rollback", "--json")
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    assert seen[-1] == {"webapp": {"commit": good[:12], "strict": False}}
    assert doc["code_targets"] == seen[-1] and doc["code_kept"] == []
    assert applymod.PREV_FALLBACK_NOTE not in doc["notes"]
    # The pins swap; previous now names the bad code that ran before the rollback.
    swapped = lock_of(world)["envs"]["production"]["previous"]
    assert swapped["commit"] == bad and swapped["containers"]["webapp"]["commit"] == bad[:12]

    # A container the lock names with no commit is kept and reported.
    _stamp(box, "webapp", good)
    later = edit_app(world, 'LOG_LEVEL = "debug"', 'LOG_LEVEL = "warn"')
    assert do_up(world)["result"] == "ok" and lock_of(world)["commit"] == later
    raw = lock_of(world)
    raw["envs"]["production"]["previous"]["containers"]["webapp"]["commit"] = None
    lockfile.write(lockfile.lock_path(world["fleet"], "webapp"), raw)
    commit_all(world["fleet"], "no commit for webapp")
    doc = json.loads(cli(world, "rollback", "--json").stdout)
    assert doc["code_targets"] == {}
    assert doc["code_kept"] == [
        {"box": "box-1", "container": "webapp", "reason": applymod.LOCK_NO_COMMIT}
    ]
    assert f"code: kept webapp ({applymod.LOCK_NO_COMMIT})" in doc["notes"]

    # A lock from before 2.2.0 has no map: the box's <env>.prev.json, with a note.
    assert do_up(world, at=later)["result"] == "ok"
    _pre_2_2_lock(world)
    doc = json.loads(cli(world, "rollback", "--json").stdout)
    assert doc["code_targets"] == {"webapp": {"source": "prev", "strict": False}}
    assert applymod.PREV_FALLBACK_NOTE in doc["notes"]


def test_up_runs_backup_tag_on_backup_change(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A volume backup change is a safe ``backup`` step; ``bay up`` runs the backup tag anyway.

    Since 2.23.2 the backup tag is in the default tags (``UP_DEPLOY_TAGS``), so
    the deployer gets no ``tags`` argument, with or without the step.

    With ``backup_enabled`` unset or false in the box env's group_vars, the
    plan says that no backup runs.
    """
    tags: list[str | None] = []

    def deploy(
        cx: Context, box_env: str, *, config_files_root: Path | None = None, **extra: Any
    ) -> None:
        tags.append(extra.pop("tags", None))
        box.deploy(cx, box_env, config_files_root=config_files_root)

    monkeypatch.setattr(applymod, "default_deploy", deploy)
    do_up(world)
    assert tags == [None]

    # The default backup = true: a volume_backups entry, one backup step.
    edit_app(world, 'volume = "data"\nbackup = false\n', 'volume = "data"\n')
    plan = make(world)
    backup = [s for s in plan["steps"] if s["kind"] == "backup"]
    assert [(s["action"], s["risk"], s["container"], s["project"]) for s in backup] == [
        ("update", "safe", "webapp", "webapp")
    ]
    assert "new volume backup of webapp-data (webapp)" in backup[0]["reason"]
    assert plan["verdict"] == "auto"
    assert planmod.BACKUP_DISABLED_NOTE in plan["notes"]
    import jsonschema

    schema = json.loads((ROOT / "src/bay_cli/schemas/plan.schema.json").read_text())
    jsonschema.validate(plan, schema)

    result = do_up(world)
    assert tags[-1] is None
    assert result["deploy_tags"] == "deploy_stack,backup"
    assert [s["kind"] for s in result["steps"] if s["kind"] == "backup"] == ["backup"]
    data = yaml.safe_load((world["fleet"] / GENERATED_SERVICES).read_text().split("\n", 1)[1])
    assert data["volume_backups"] == {"webapp-data": {"container": "webapp", "path": "/data"}}
    # Nothing changed since: no backup step, the default tags again.
    assert not [s for s in make(world)["steps"] if s["kind"] == "backup"]

    # backup_enabled true in the box env: a schedule change has no note.
    (world["fleet"] / "group_vars" / "production" / "backup.yml").write_text(
        "---\nbackup_enabled: true\n"
    )
    commit_all(world["fleet"], "backups on")
    edit_app(world, "[deploy.production]", "[backup]\nhour = 4\n\n[deploy.production]")
    plan = make(world)
    backup = [s for s in plan["steps"] if s["kind"] == "backup"]
    assert len(backup) == 1 and "changed: schedule" in backup[0]["reason"]
    assert planmod.BACKUP_DISABLED_NOTE not in plan["notes"]
    assert do_up(world)["deploy_tags"] == "deploy_stack,backup"
    # No step any more: the same tags, the backup role still runs.
    assert do_up(world)["deploy_tags"] == "deploy_stack,backup"
    assert tags[-1] is None


def test_volume_owner_only_change_plans_and_deploys(
    world: dict[str, Path], box: FakeBox
) -> None:
    """An owner on a mounted volume is one destructive ``volume`` step and no container change."""
    import jsonschema

    do_up(world)
    edit_app(world, 'volume = "data"\n', 'volume = "data"\nowner = "1000:1000"\n')
    plan = make(world)
    assert [(s["kind"], s["action"], s["risk"], s["resource"], s["container"], s["project"])
            for s in plan["steps"]] == [
        ("volume", "update", "destructive", "webapp-data", "webapp", "webapp")
    ]
    assert plan["verdict"] == "approve"
    assert plan["unsupported"] == []
    assert plan["blockers"] == []
    assert plan["scope"]["boxes"] == ["box-1"]
    schema = json.loads((ROOT / "src/bay_cli/schemas/plan.schema.json").read_text())
    jsonschema.validate(plan, schema)

    # Not approved: bay up stops. Approved: the box deploys and the file carries the entry.
    result = cli(world, "up", "--json")
    assert result.exit_code == 10, result.output
    cli(world, "approve", plan["plan_id"], "--reason", "owner")
    do_up(world, plan_id=plan["plan_id"])
    data = yaml.safe_load((world["fleet"] / GENERATED_SERVICES).read_text().split("\n", 1)[1])
    assert data["volume_owners"] == {"webapp-data": {"container": "webapp", "owner": "1000:1000"}}
    # Nothing changed since: no step, the verdict is auto.
    again = make(world)
    assert again["steps"] == [] and again["verdict"] == "auto"

    # Removing the owner is safe.
    edit_app(world, 'owner = "1000:1000"\n', "")
    plan = make(world)
    assert [(s["kind"], s["risk"]) for s in plan["steps"]] == [("volume", "safe")]
    assert plan["verdict"] == "auto"


def test_volume_owner_on_a_new_project_is_safe(world: dict[str, Path], box: FakeBox) -> None:
    """A first plan: the container is created (it has no volume step) and the owner step is safe."""
    edit_app(world, 'volume = "data"\n', 'volume = "data"\nowner = "1000"\n')
    plan = make(world)
    assert plan["verdict"] == "auto"
    kinds = [(s["kind"], s["action"], s["risk"]) for s in plan["steps"]]
    assert ("container", "create", "safe") in kinds
    owner = [s for s in plan["steps"] if s["kind"] == "volume" and s["action"] == "update"]
    assert [(s["risk"], s["resource"]) for s in owner] == [("safe", "webapp-data")]
    assert owner[0]["reason"] == "new volume webapp-data gets owner 1000"
    assert {s["risk"] for s in plan["steps"]} == {"safe"}


def _failed_up(result_over: dict[str, Any]) -> Any:
    result = {
        "project": "webapp", "projects": ["webapp"], "env": "production", "box_env": "production",
        "commit": "a" * 40, "error": "the box said no", "steps": [], "notes": [],
    }
    result.update(result_over)

    def failing(*_a: Any, **_k: Any) -> Any:
        raise applymod.DeployFailed(result)

    return failing


def test_failed_up_with_extra_tags_names_the_deploy_retry(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """services.yml is committed by then, so a second `bay up` plans no step and skips the tags."""
    tags = "deploy_stack,backup,headscale,traefik"
    monkeypatch.setattr(applymod, "up", _failed_up({"deploy_tags": tags}))
    out = cli(world, "up", "--project", "webapp")
    assert out.exit_code == 1
    text = " ".join(out.output.split())
    assert f"bay deploy production --tags {tags}" in text
    assert "second bay up plans no step" in text


def test_failed_up_with_the_plain_tags_gives_no_deploy_retry(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default tags hold backup since 2.23.2: a second `bay up` is the retry."""
    monkeypatch.setattr(applymod, "up", _failed_up({"deploy_tags": applymod.UP_DEPLOY_TAGS}))
    out = cli(world, "up", "--project", "webapp")
    assert out.exit_code == 1
    assert "bay deploy" not in out.output and "--tags" not in out.output
    assert "bay show says HALF" in " ".join(out.output.split())


def test_failed_route_only_up_names_the_deploy_retry(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        applymod, "up_env",
        _failed_up({"route_only": True, "deploy_tags": "deploy_stack,headscale,traefik"}),
    )
    out = cli(world, "up", "production", cwd=world["fleet"])
    assert out.exit_code == 1
    text = " ".join(out.output.split())
    assert "bay deploy production --tags deploy_stack,headscale,traefik" in text
    assert "run bay up production again" not in text


def test_plan_names_every_code_move(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M120/03: every code move bay up sends is a plan step or a plan note.

    One fixture receipt per case goes through `bay plan` and then through the
    `bay up` code-target path. A target is a move when the receipt does not
    say the container already runs that commit; each move must be a step of
    the plan that names the container, or the plan's note for unknown running
    code.
    """
    seen = _code_deploys(monkeypatch, box)
    first = _build_app(world)
    assert do_up(world)["result"] == "ok"

    def check(running: str | None, *, expect: str) -> dict[str, Any]:
        row = box.container("webapp")
        row["commit"] = running[:12] if running else None
        row["image_ref"] = row["image"]
        receipt = copy.deepcopy(box.receipts["production"])
        plan = make(world)
        up = do_up(world)
        assert up["result"] == "ok", up
        targets = seen[-1] or {}
        assert targets == up["code_targets"]
        commits = planmod.running_commits([{"box": "box-1", "receipt": receipt}], set(targets))
        # A step that names the container: the code step, or another step of
        # it that already says the container changes (docs/plan.md).
        stepped = {s["container"] for s in plan["steps"] if s["container"]}
        moves = []
        for name, target in targets.items():
            pin = str(target["commit"])[:12]
            if commits.get(name) == pin:
                continue  # the box already runs it: codepin answers noop
            moves.append(name)
            note = planmod.unknown_code_note(
                name, fake_host("box-1"), pin, strict=bool(target.get("strict"))
            )
            assert name in stepped or note in plan["notes"], (name, plan)
        by = {"step": stepped & set(moves), "note": set(moves) - stepped}
        assert moves and by[expect] == set(moves), (expect, plan)
        return plan

    # Unknown: no commit label and no single commit tag. A note, not a step.
    plan = check(None, expect="note")
    assert (
        f"code of webapp on {fake_host('box-1')} is unknown (no commit label or tag); "
        f"up will try to pin it to {first[:12]}" in plan["notes"]
    )
    assert plan["steps"] == []
    # Older than WANTED (a held build): a step.
    _push_code(world, "v2")
    check(first, expect="step")
    # Pin mode: another commit than the pin is a step; unknown is still a note.
    edit_app(world, "[deploy.production]\n", '[deploy.production]\ntrack = "pin"\n')
    check("abcdef0123456789", expect="step")
    plan = check(None, expect="note")
    # Pin mode sends a strict target: the note says up may stop, not "try".
    wanted12 = lock_of(world)["envs"]["production"]["commit"][:12]
    assert (
        f"code of webapp on {fake_host('box-1')} is unknown (no commit label or tag); "
        "up will stop unless "
        f"{fake_host('box-1')} has or can pull an image tagged {wanted12} (track pin)"
        in plan["notes"]
    )
    assert not any("up will try to pin" in n for n in plan["notes"])
    # Config unchanged now: the step is the code step itself.
    plan = check("abcdef0123456789", expect="step")
    assert [(s["kind"], s["container"]) for s in plan["steps"]] == [("image", "webapp")]
    # The box runs the pin: no move, no step, no note.
    _stamp(box, "webapp", lock_of(world)["envs"]["production"]["commit"])
    plan = make(world)
    assert plan["steps"] == []
    assert not any(n.startswith("code of webapp") for n in plan["notes"])


def test_unknown_code_note_without_a_code_target() -> None:
    """A project in the fleet (or the adopt commit) gets no code target: the note says less."""
    assert planmod.unknown_code_note("web", "box-1", None) == (
        "code of web on box-1 is unknown (no commit label or tag)"
    )
    entries = [
        {"box": "box-1", "receipt": {"containers": [
            {"name": "web", "commit": None, "action": "noop"},
            {"name": "api", "commit": "abcdef012345", "action": "noop"},
            {"name": "gone", "commit": None, "action": "remove"},
            {"name": "other", "commit": None, "action": "noop"},
        ]}},
        {"box": "box-2", "receipt": None, "error": "unreachable"},
    ]
    assert planmod.unknown_code(entries, {"web", "api", "gone"}) == [("web", "box-1")]


def test_up_results_carry_the_tags_the_deploy_used(world: dict[str, Path], box: FakeBox) -> None:
    assert do_up(world)["deploy_tags"] == applymod.UP_DEPLOY_TAGS


# ── previous names the last confirmed pin (2.12.0) ──────────────────────────


def _pin(world: dict[str, Path]) -> str:
    return str(lock_of(world)["envs"]["production"]["commit"])


def _previous(world: dict[str, Path]) -> str | None:
    prev = lock_of(world)["envs"]["production"].get("previous")
    return str(prev["commit"]) if prev else None


def _up_that_fails(world: dict[str, Path], box: FakeBox) -> None:
    box.fail = True
    with pytest.raises(applymod.DeployFailed):
        do_up(world)
    box.fail = False
    assert lock_of(world)["envs"]["production"]["result"] == "failed"


def _rollback(world: dict[str, Path]) -> dict[str, Any]:
    return applymod.rollback(project(world), planmod.PlanOptions())


def _seq_start(world: dict[str, Path]) -> tuple[str, str]:
    """ok W, then X committed (not yet up). Returns (W, X)."""
    do_up(world)
    w = _pin(world)
    x = edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "x"')
    return w, x


def test_previous_a_failed_up_then_rollback(world: dict[str, Path], box: FakeBox) -> None:
    w, x = _seq_start(world)
    _up_that_fails(world, box)
    assert _pin(world) == x and _previous(world) == w
    _rollback(world)
    assert _pin(world) == w
    # The failed X never becomes previous, and a previous equal to the pin is dropped.
    assert _previous(world) is None


def test_previous_b_failed_up_then_ok_up_then_rollback(
    world: dict[str, Path], box: FakeBox
) -> None:
    w, x = _seq_start(world)
    _up_that_fails(world, box)
    y = edit_app(world, 'LOG_LEVEL = "x"', 'LOG_LEVEL = "y"')
    do_up(world)
    assert _pin(world) == y and _previous(world) == w  # not the failed X
    _rollback(world)
    assert _pin(world) == w and _previous(world) == y


def test_previous_c_rollback_twice_swaps(world: dict[str, Path], box: FakeBox) -> None:
    w, x = _seq_start(world)
    do_up(world)
    assert _pin(world) == x and _previous(world) == w
    _rollback(world)
    assert _pin(world) == w and _previous(world) == x
    _rollback(world)
    assert _pin(world) == x and _previous(world) == w


def test_previous_d_failed_up_then_same_up_ok_then_rollback(
    world: dict[str, Path], box: FakeBox
) -> None:
    w, x = _seq_start(world)
    _up_that_fails(world, box)
    do_up(world)
    assert _pin(world) == x and _previous(world) == w
    assert lock_of(world)["envs"]["production"]["result"] == "ok"
    _rollback(world)
    assert _pin(world) == w and _previous(world) == x


def test_previous_of_another_project_skips_its_failed_pin(
    world: dict[str, Path], box: FakeBox
) -> None:
    """_pin_deployed: another project of the box env follows the same rule."""
    status = world["fleet"] / "projects" / "status" / "bay.toml"
    status.parent.mkdir()
    status.write_text(STATUS_TOML)
    s1 = commit_all(world["fleet"], "add status")
    cx = cx_of(world)

    def up_status() -> None:
        applymod.up(planmod.load_project(cx, "status", cwd=world["fleet"]),
                    planmod.PlanOptions())

    up_status()
    s2 = _edit_in_fleet(status, world, 'MODE = "one"', 'MODE = "two"')
    box.fail = True
    with pytest.raises(applymod.DeployFailed):
        up_status()
    box.fail = False
    path = lockfile.lock_path(world["fleet"], "status")
    raw = lockfile.read(path)
    assert raw is not None and raw["envs"]["production"]["commit"] == s2
    assert raw["envs"]["production"]["previous"]["commit"] == s1
    # The project pin moves on without this env (as a bay up of another env does).
    s3 = _edit_in_fleet(status, world, 'MODE = "two"', 'MODE = "three"')
    raw["commit"] = s3
    lockfile.write(path, raw)
    commit_all(world["fleet"], "status pin moved by another env")
    do_up(world)  # webapp's up deploys the whole box env and pins status at s3
    raw = lockfile.read(path)
    assert raw is not None and raw["envs"]["production"]["commit"] == s3
    assert raw["envs"]["production"]["result"] == "ok"
    assert raw["envs"]["production"]["previous"]["commit"] == s1  # not the failed s2


# ── review 4: results are per box ───────────────────────────────────────────


def _two_boxes_status_on_one(world: dict[str, Path], webapp_box: str) -> Path:
    """Two boxes in one box env: status (in the fleet) on box-1, webapp on ``webapp_box``."""
    (world["fleet"] / "bay.fleet.toml").write_text(TWO_BOXES)
    commit_all(world["fleet"], "two boxes")
    _recompile(world, "compile two boxes")
    if webapp_box != "box-1":
        edit_app(world, "[deploy.production]\n", f'[deploy.production]\nbox = "{webapp_box}"\n')
    status = world["fleet"] / "projects" / "status" / "bay.toml"
    status.parent.mkdir()
    status.write_text(STATUS_TOML)
    commit_all(world["fleet"], "add status")
    return status


def _up_status(world: dict[str, Path], **kw: Any) -> dict[str, Any]:
    proj = planmod.load_project(cx_of(world), "status", cwd=world["fleet"])
    return applymod.up(proj, planmod.PlanOptions(**kw))


def test_unrelated_failure_on_another_box_keeps_a_confirmed_pin(
    world: dict[str, Path], box: FakeBox
) -> None:
    """The reviewer's sequence: W ok, X ok, status fails on box-1, Y ok, rollback -> X."""
    status = _two_boxes_status_on_one(world, "box-2")
    do_up(world)
    w = _pin(world)
    assert lock_of(world)["envs"]["production"]["box"] == "box-2"
    x = edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "x"')
    do_up(world)
    assert _pin(world) == x and _previous(world) == w
    _up_status(world)
    _edit_in_fleet(status, world, 'MODE = "one"', 'MODE = "two"')
    box.fail_boxes = {"box-1"}
    with pytest.raises(applymod.DeployFailed) as err:
        # --all-boxes: the run deploys box-2 too, as every run did before 2.13.
        _up_status(world, all_boxes=True)
    box.fail_boxes = set()
    assert err.value.exit_code == 1 and err.value.result["result"] == "failed"
    rows = {r["project"]: r["result"] for r in err.value.result["pinned"]}
    assert rows == {"status": "failed", "webapp": "ok"}
    record = lock_of(world)["envs"]["production"]
    assert (record["commit"], record["result"]) == (x, "ok")
    y = edit_app(world, 'LOG_LEVEL = "x"', 'LOG_LEVEL = "y"')
    do_up(world)
    assert _pin(world) == y and _previous(world) == x
    _rollback(world)
    assert _pin(world) == x


def test_a_box_the_deploy_never_reached_keeps_its_records(
    world: dict[str, Path], box: FakeBox
) -> None:
    status = _two_boxes_status_on_one(world, "box-2")
    do_up(world)
    _up_status(world)
    before = lockfile.lock_path(world["fleet"], "webapp").read_bytes()
    _edit_in_fleet(status, world, 'MODE = "one"', 'MODE = "two"')
    box.fail_boxes, box.unreached = {"box-1"}, {"box-2"}
    with pytest.raises(applymod.DeployFailed) as err:
        _up_status(world)
    box.fail_boxes, box.unreached = set(), set()
    # No stamp, no deployed_at, no receipt hash: the record is as it was.
    assert lockfile.lock_path(world["fleet"], "webapp").read_bytes() == before
    assert [r["project"] for r in err.value.result["pinned"]] == ["status"]


def test_a_member_whose_box_has_no_new_receipt_is_failed(
    world: dict[str, Path], box: FakeBox
) -> None:
    _two_boxes_status_on_one(world, "box-2")
    do_up(world)
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "x"')
    box.unreached = {"box-2"}  # the run reports no error, but box-2 never wrote a receipt
    with pytest.raises(applymod.DeployFailed) as err:
        do_up(world)
    box.unreached = set()
    assert "no receipt from this deploy on box box-2" in str(err.value.result["error"])
    assert lock_of(world)["envs"]["production"]["result"] == "failed"
    # status on box-1 got the new receipt: ok.
    raw = lockfile.read(lockfile.lock_path(world["fleet"], "status"))
    assert raw is not None and raw["envs"]["production"]["result"] == "ok"


def test_a_failed_box_keeps_the_confirmed_pins_it_did_not_move(
    world: dict[str, Path], box: FakeBox
) -> None:
    """review 3, B: one box, one receipt. A confirmed pin this run did not move stays ok."""
    status = _two_boxes_status_on_one(world, "box-1")
    do_up(world)
    _up_status(world)
    before = lockfile.lock_path(world["fleet"], "webapp").read_bytes()
    _edit_in_fleet(status, world, 'MODE = "one"', 'MODE = "two"')
    box.fail_boxes = {"box-1"}
    with pytest.raises(applymod.DeployFailed) as err:
        _up_status(world)
    box.fail_boxes = set()
    assert lockfile.lock_path(world["fleet"], "webapp").read_bytes() == before
    assert [r["project"] for r in err.value.result["pinned"]] == ["status"]


def test_a_failed_box_marks_failed_a_pin_this_run_moved(
    world: dict[str, Path], box: FakeBox
) -> None:
    """The limit that stays: a pin that moves on a failed box is failed."""
    _two_boxes_status_on_one(world, "box-1")
    do_up(world)
    _up_status(world)
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "x"')
    box.fail_boxes = {"box-1"}
    with pytest.raises(applymod.DeployFailed):
        do_up(world)
    box.fail_boxes = set()
    assert lock_of(world)["envs"]["production"]["result"] == "failed"


def test_the_reviewers_one_box_sequence_rolls_back_to_x(
    world: dict[str, Path], box: FakeBox
) -> None:
    """W ok, X ok, status fails on the same box, Y ok, rollback -> X."""
    do_up(world)
    w = _pin(world)
    x = edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "x"')
    do_up(world)
    assert _pin(world) == x and _previous(world) == w
    status = world["fleet"] / "projects" / "status" / "bay.toml"
    status.parent.mkdir()
    status.write_text(STATUS_TOML)
    commit_all(world["fleet"], "add status")
    _up_status(world)
    _edit_in_fleet(status, world, 'MODE = "one"', 'MODE = "two"')
    box.fail = True
    with pytest.raises(applymod.DeployFailed):
        _up_status(world)
    box.fail = False
    record = lock_of(world)["envs"]["production"]
    assert (record["commit"], record["result"]) == (x, "ok")
    y = edit_app(world, 'LOG_LEVEL = "x"', 'LOG_LEVEL = "y"')
    do_up(world)
    assert _pin(world) == y and _previous(world) == x
    _rollback(world)
    assert _pin(world) == x


# ── review 3, K: a receipt names the inventory host, the lock names the box ──


def test_receipts_from_address_hosts_count_for_their_fleet_boxes(
    world: dict[str, Path], box: FakeBox
) -> None:
    """On a real fleet the receipt ``box`` is an address. The deploy is ok on both boxes."""
    _two_boxes_status_on_one(world, "box-2")
    result = do_up(world)
    entries = box.read(cx_of(world), "production")
    assert sorted(e["box"] for e in entries) == ["192.0.2.11", "192.0.2.12"]
    assert result["result"] == "ok", result
    rows = {r["project"]: r["result"] for r in result["pinned"]}
    assert rows == {"webapp": "ok", "status": "ok"}
    assert lock_of(world)["envs"]["production"]["result"] == "ok"
    assert {r["box"] for r in result["applied"]} <= set(FAKE_HOSTS.values())


def test_a_receipt_host_that_maps_to_no_box_is_reported(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = box.read

    def read(cx: Context, box_env: str) -> list[dict[str, Any]]:
        out = real(cx, box_env)
        stray = copy.deepcopy(out[0])
        stray["box"] = "198.51.100.7"
        if stray["receipt"]:
            stray["receipt"]["box"] = "198.51.100.7"
        return [*out, stray]

    monkeypatch.setattr(planmod, "default_receipt_reader", read)
    result = do_up(world)
    assert result["result"] == "ok"
    assert any(
        n.startswith("host 198.51.100.7: its receipt maps to no box of production")
        for n in result["notes"]
    ), result["notes"]


def test_host_boxes_follows_the_inventory_groups(tmp_path: Path) -> None:
    from bay_cli import receipts

    (tmp_path / "hosts").mkdir()
    (tmp_path / "hosts" / "production").write_text(FAKE_INVENTORY)
    one = {"box-1": {"env": "production"}}
    assert receipts.host_boxes(tmp_path, one, "production") == {
        "192.0.2.11": ["box-1"], "192.0.2.12": ["box-1"]
    }
    two = {"box-1": {"env": "production", "group": "one"},
           "box-2": {"env": "production", "group": "two"},
           "other": {"env": "staging"}}
    assert receipts.host_boxes(tmp_path, two, "production") == {
        "192.0.2.11": ["box-1"], "192.0.2.12": ["box-2"]
    }
    # Two boxes in one group: the host runs both.
    shared = {
        "a": {"env": "production", "group": "one"},
        "b": {"env": "production", "group": "one"},
    }
    assert receipts.host_boxes(tmp_path, shared, "production") == {"192.0.2.11": ["a", "b"]}
    # A box named after its host line (no group) gets that host.
    (tmp_path / "hosts" / "production").write_text("[production]\nbox-1 ansible_host=192.0.2.11\n")
    assert receipts.host_boxes(tmp_path, one, "production") == {"box-1": ["box-1"]}


def test_a_box_with_a_group_gets_only_that_groups_hosts(tmp_path: Path) -> None:
    """review 4, item 6: a box named like another group does not take that group's hosts."""
    from bay_cli import receipts

    (tmp_path / "hosts").mkdir()
    (tmp_path / "hosts" / "production").write_text(
        "[production:children]\neu\neu2\n\n[eu]\n192.0.2.11\n\n[eu2]\n192.0.2.12\n"
    )
    boxes = {"eu-1": {"env": "production", "group": "eu"},
             "eu": {"env": "production", "group": "eu2"}}
    assert receipts.host_boxes(tmp_path, boxes, "production") == {
        "192.0.2.11": ["eu-1"], "192.0.2.12": ["eu"]
    }


# ── review 4, item 2: no host-to-box map means the env-wide rule of 2.11 ────


def _no_map(monkeypatch: pytest.MonkeyPatch, names: dict[str, list[str]] | None) -> None:
    from bay_cli import receipts

    def read(fleet_root: Path, framework_root: Path | None = None) -> dict[str, list[str]]:
        if names is None:
            raise RuntimeError("inventory parse error")
        return names

    monkeypatch.setattr(receipts, "inventory_names", read)


@pytest.mark.parametrize(
    ("names", "why"),
    [
        (None, "cannot read the inventory of production: inventory parse error"),
        ({"production": []}, "the inventory has no host in production"),
        ({"production": ["192.0.2.11"], "one": ["192.0.2.11"]},
         "box box-2 of production maps to no inventory host"),
    ],
    ids=["unreadable", "no-host", "box-with-no-host"],
)
def test_no_host_map_keeps_a_good_deploy_ok(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch,
    names: dict[str, list[str]] | None, why: str,
) -> None:
    _two_boxes_status_on_one(world, "box-2")
    _no_map(monkeypatch, names)
    result = do_up(world)
    assert result["result"] == "ok", result
    assert {r["project"]: r["result"] for r in result["pinned"]} == {"webapp": "ok", "status": "ok"}
    assert lock_of(world)["envs"]["production"]["result"] == "ok"
    notes = [n for n in result["notes"] if n.startswith("per-box results were not available")]
    assert len(notes) == 1 and f"({why})" in notes[0], result["notes"]
    # Host names are never taken for box names.
    assert not any("maps to no box" in n for n in result["notes"])


def test_no_host_map_and_a_failed_box_fails_the_whole_env(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    _two_boxes_status_on_one(world, "box-2")
    _no_map(monkeypatch, None)
    box.fail_boxes = {"box-2"}
    with pytest.raises(applymod.DeployFailed) as caught:
        do_up(world)
    rows = {r["project"]: r["result"] for r in caught.value.result["pinned"]}
    assert rows == {"webapp": "failed", "status": "failed"}


def _status_up(world: dict[str, Path]) -> Any:
    cx = cx_of(world)
    return lambda: applymod.up(
        planmod.load_project(cx, "status", cwd=world["fleet"]), planmod.PlanOptions()
    )


@pytest.mark.parametrize("case", ["unreadable", "box-without-host", "per-box"])
def test_a_failed_deploy_that_reached_no_box_keeps_the_other_records(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """review 5, C1: with no map, no receipt from this deploy stamps nothing ok."""
    fleet = world["fleet"]
    do_up(world)
    if case == "box-without-host":
        toml = (fleet / "bay.fleet.toml").read_text()
        (fleet / "bay.fleet.toml").write_text(toml.replace(
            '[boxes.box-1]\nenv = "production"\n',
            '[boxes.box-1]\nenv = "production"\ngroup = "one"\n\n'
            '[boxes.box-3]\nenv = "production"\ngroup = "three"\n',
        ))
        commit_all(fleet, "plan box-3; its host is not in the inventory yet")
        do_up(world, force=True, reason="regroup")
    status = fleet / "projects" / "status" / "bay.toml"
    status.parent.mkdir()
    status.write_text(STATUS_TOML)
    commit_all(fleet, "add status")
    up = _status_up(world)
    up()
    # webapp: its own deploy of a new pin failed.
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "x"')
    box.fail = True
    with pytest.raises(applymod.DeployFailed):
        do_up(world)
    before = lock_of(world)["envs"]["production"]
    assert before["result"] == "failed"
    if case == "unreadable":
        _no_map(monkeypatch, None)
    # status: a failed deploy that reached no box.
    _edit_in_fleet(status, world, 'MODE = "one"', 'MODE = "two"')
    box.unreached = {"box-1", "box-2", "box-3"}
    with pytest.raises(applymod.DeployFailed) as caught:
        up()
    assert lock_of(world)["envs"]["production"] == before
    rows = {r["project"]: r["result"] for r in caught.value.result["pinned"]}
    assert rows == {"status": "failed"}
    fallback = any(
        n.startswith("per-box results were not available") for n in caught.value.result["notes"]
    )
    assert fallback == (case != "per-box")


def test_the_inventory_is_read_once_with_the_deploy_environment(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess as sp

    from bay_cli import receipts

    calls: list[dict[str, Any]] = []
    real = sp.run

    def run(cmd: list[str], **kw: Any) -> Any:
        if "ansible-inventory" in cmd:
            calls.append({"cmd": cmd, **kw})
        return real(cmd, **kw)

    monkeypatch.setattr(receipts.subprocess, "run", run)
    cx = cx_of(world)
    assert do_up(world)["result"] == "ok"
    assert len(calls) == 1
    call = calls[0]
    assert call["cwd"] == world["fleet"]
    vendor = str(cx.framework_root / "vendor" / "collections")
    assert call["env"]["ANSIBLE_COLLECTIONS_PATH"] == vendor
    assert call["env"]["ANSIBLE_ROLES_PATH"].endswith(str(cx.framework_root / "roles"))
    assert call["cmd"][-1] == "--graph"


def test_the_inventory_read_needs_no_vault_password(tmp_path: Path) -> None:
    """``--graph`` loads no variables, so a vaulted group_vars file does not stop it."""
    from bay_cli import receipts

    (tmp_path / "hosts").mkdir()
    (tmp_path / "hosts" / "production").write_text(FAKE_INVENTORY)
    (tmp_path / "group_vars" / "production").mkdir(parents=True)
    (tmp_path / "group_vars" / "production" / "secrets.yml").write_text(
        "$ANSIBLE_VAULT;1.1;AES256\n6162\n"
    )
    names = receipts.inventory_names(tmp_path)
    assert names["production"] == ["192.0.2.11", "192.0.2.12"]
    assert names["two"] == ["192.0.2.12"]


def test_a_claim_on_the_old_box_env_of_a_move_blocks(
    world: dict[str, Path], box: FakeBox
) -> None:
    """review 3, D: the move also deploys its old box env, so a claim there blocks."""
    (world["fleet"] / "bay.fleet.toml").write_text(TWO_BOX_ENVS)
    (world["fleet"] / "hosts" / "edge").write_text(f"[edge]\n{fake_host('box-2')}\n")
    edge = world["fleet"] / "group_vars" / "edge"
    edge.mkdir()
    shutil.copy2(world["fleet"] / "group_vars" / "production" / "secrets.yml", edge)
    commit_all(world["fleet"], "two box envs")
    _recompile(world, "compile two box envs")  # the entries name their box env now
    edit_app(world, 'needs = ["postgres"]\n', "")
    edit_app(world, VOLUME_MOUNT, "")
    do_up(world)
    path = lockfile.lock_path(world["fleet"], "webapp")
    raw = lockfile.read(path)
    assert raw is not None
    from bay_cli import fleetsync

    raw["envs"]["production"].update(
        {"result": "pending", "claimed_by": "machine-z", "claimed_at": fleetsync.now_iso()}
    )
    lockfile.write(path, raw)
    commit_all(world["fleet"], "machine-z deploys production")
    edit_app(world, "[deploy.production]\n", '[deploy.production]\nbox = "box-2"\n')
    plan = make(world)
    assert (plan["box_env"], plan["moves"][0]["from_box_env"]) == ("edge", "production")
    assert plan["reason"] == "env_busy"
    assert plan["holder"]["box_env"] == "production"
