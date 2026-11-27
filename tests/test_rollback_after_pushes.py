"""Plain ``bay rollback`` after code-only pushes (2.28.0): two guards.

The story: ``bay up`` at Z, a push Y, ``bay up`` at A, then the pushes B, C, D that
the box deployed (the lock is untouched, the receipt names D). The lock's
``previous.containers`` names Y, the code that ran before the ``bay up`` at A.

* Guard 1: the image of the target T must be on the box, before anything moves.
  Without it, the rollback stops (exit 1) and ``--force`` does not skip it.
* Guard 2: the box runs code that no ``bay up`` deployed (R is neither the pin
  nor T). The plan gets a destructive ``image`` step: exit 10, and ``--force
  --reason`` or ``bay approve`` goes on.

The fake box: a recording deployer that runs ``bay_reconcile.codepin.plan_moves`` on
the code targets ``bay up`` sends, against a fake image store, and stamps the receipt
with the commit the box runs afterwards (a push stamps it the same way, see ``_stamp``).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_plan_up import (  # noqa: E402,F401  (fixtures are used by name)
    BANNED,
    FakeBox,
    _build_app,
    _git_identity,
    _Images,
    _push_code,
    _stamp as _stamp_plain,
    box,
    cli,
    commit_all,
    do_up,
    edit_app,
    git,
    lock_of,
    world,
)

from bay_cli import apply as applymod  # noqa: E402
from bay_cli import lockfile  # noqa: E402
from bay_cli import plan as planmod  # noqa: E402
from bay_cli.context import Context  # noqa: E402
from bay_reconcile import codepin  # noqa: E402
from bay_reconcile import receipt as box_receipt  # noqa: E402

REPO = "app/webapp"


def _stamp(box: FakeBox, name: str, commit: str) -> None:
    """:func:`test_plan_up._stamp`, and the image the container runs (a real receipt has one)."""
    box.container(name)["image"] = f"{REPO}:{commit[:12]}"
    _stamp_plain(box, name, commit)


class Scenario:
    """Commits and the fake image store of one run."""

    def __init__(self) -> None:
        self.z = self.y = self.a = ""
        self.pushes: dict[str, str] = {}  # "B" | "C" | "D" -> commit
        self.images = _Images({})
        self.targets: list[Any] = []
        self.asked: list[str] = []  # the image repos the CLI asked the box about

    def add_image(self, commit: str) -> None:
        self.images.ids[f"{REPO}:{commit[:12]}"] = f"sha256:{commit[:12]}"
        self.images.ids[f"{REPO}:latest"] = f"sha256:{commit[:12]}"

    def drop_image(self, commit: str) -> None:
        self.images.ids.pop(f"{REPO}:{commit[:12]}", None)

    def tags_on_box(self) -> list[str]:
        """The commit tags the fake box has for the image repo (``docker image ls``)."""
        return sorted(
            r.rsplit(":", 1)[1]
            for r in self.images.ids
            if r.startswith(REPO + ":") and not r.endswith((":latest", ":previous"))
        )


def _install_deployer(
    monkeypatch: pytest.MonkeyPatch, box: FakeBox, sc: Scenario
) -> None:
    """A deploy that runs the box side of the code targets and re-stamps the receipt."""

    def deploy(
        cx: Context,
        box_env: str,
        *,
        config_files_root: Path | None = None,
        code_targets: Any = None,
        **kw: Any,
    ) -> None:
        sc.targets.append(code_targets)
        before = (box.receipts.get(box_env) or {}).get("containers") or []
        ran = next((c.get("commit") for c in before if c["name"] == "webapp"), None)
        box.deploy(cx, box_env, config_files_root=config_files_root, **kw)
        stamped = ran  # no target (or a kept move): the container keeps its code
        if code_targets:
            rows = [
                {**dict(t), "name": n, "image": f"{REPO}:latest"}
                for n, t in code_targets.items()
            ]
            moves = codepin.plan_moves(rows, sc.images)
            box.receipts[box_env]["code_moves"] = box_receipt._code_moves(
                [m.to_dict() for m in moves]
            )
            for m in moves:
                if m.status in ("retag", "noop") and m.name == "webapp":
                    stamped = str(code_targets[m.name]["commit"])[:12]
        if stamped:
            _stamp(box, "webapp", stamped)

    monkeypatch.setattr(applymod, "default_deploy", deploy)


def _push(world: dict[str, Path], box: FakeBox, sc: Scenario, label: str) -> str:
    """A code-only push the box deploys: image tagged, receipt stamped, lock untouched."""
    lock_before = json.dumps(lock_of(world), sort_keys=True)
    commit = _push_code(world, f"code {label}")
    sc.add_image(commit)
    _stamp(box, "webapp", commit)
    sc.pushes[label] = commit
    assert json.dumps(lock_of(world), sort_keys=True) == lock_before  # a push never moves the lock
    return commit


def build_scenario(
    world: dict[str, Path],
    box: FakeBox,
    monkeypatch: pytest.MonkeyPatch,
    *,
    target_image_on_box: bool,
) -> Scenario:
    """bay up at Z, a push Y, bay up at A (config), then pushes B, C, D."""
    sc = Scenario()
    _install_deployer(monkeypatch, box, sc)

    def lister(cx: Context, box_env: str, repo: str) -> dict[str, list[str]]:
        sc.asked.append(repo)
        return {"box-1": sc.tags_on_box()}

    monkeypatch.setattr(applymod, "default_tag_lister", lister)

    sc.z = _build_app(world)  # config + code Z
    sc.add_image(sc.z)
    assert do_up(world)["result"] == "ok"
    _stamp(box, "webapp", sc.z)

    # A push after the first up: the box deployed code Y under the pin Z.
    sc.y = _push_code(world, "code Y")
    sc.add_image(sc.y)
    _stamp(box, "webapp", sc.y)

    # The second bay up, at A (a settings change). It records what ran before it: Y.
    sc.a = edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    sc.add_image(sc.a)
    assert do_up(world)["result"] == "ok"
    record = lock_of(world)["envs"]["production"]
    assert record["commit"] == sc.a
    assert record["previous"]["commit"] == sc.z
    assert record["previous"]["containers"]["webapp"]["commit"] == sc.y[:12]
    _stamp(box, "webapp", sc.a)

    # Pushes B, C, D: deployed by the box. The lock stays at A / previous Z.
    for label in ("B", "C", "D"):
        _push(world, box, sc, label)
    after = lock_of(world)["envs"]["production"]
    assert after["commit"] == sc.a and after["previous"]["commit"] == sc.z
    assert box.container("webapp")["commit"] == sc.pushes["D"][:12]

    if not target_image_on_box:
        # The prune removed every image that no container uses: all but D's.
        for c in (sc.z, sc.y, sc.a, sc.pushes["B"], sc.pushes["C"]):
            sc.drop_image(c)
        sc.images.ids[f"{REPO}:latest"] = f"sha256:{sc.pushes['D'][:12]}"
    # The ancestry the story needs: Z < Y < A < B < C < D.
    chain = [sc.z, sc.y, sc.a, sc.pushes["B"], sc.pushes["C"], sc.pushes["D"]]
    for older, newer in zip(chain, chain[1:], strict=False):
        git(world["app"], "merge-base", "--is-ancestor", older, newer)
    return sc




# ── helpers ─────────────────────────────────────────────────────────────────


def _lock_bytes(world: dict[str, Path]) -> bytes:
    return lockfile.lock_path(world["fleet"], "webapp").read_bytes()


class Snapshot:
    """What a refused rollback must leave alone: lock bytes, fleet head, deploys, receipt."""

    def __init__(self, world: dict[str, Path], box: FakeBox) -> None:
        self.world, self.box = world, box
        self.lock = _lock_bytes(world)
        self.head = git(world["fleet"], "rev-parse", "HEAD")
        self.deploys = len(box.deploys)
        self.running = box.container("webapp")["commit"]

    def assert_untouched(self) -> None:
        assert _lock_bytes(self.world) == self.lock
        assert git(self.world["fleet"], "rev-parse", "HEAD") == self.head
        assert len(self.box.deploys) == self.deploys
        assert self.box.container("webapp")["commit"] == self.running
        record = lock_of(self.world)["envs"]["production"]
        assert "frozen" not in record and "frozen_commit" not in record
        # Nothing staged or changed in the lock or the compiled services file.
        assert git(self.world["fleet"], "status", "--porcelain", "--", "projects", "group_vars") == ""


def _image_steps(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return [s for s in doc["steps"] if s["kind"] == "image"]


# ── guard 2: the box runs pushed code ──────────────────────────────────────


def test_plain_rollback_after_pushes_stops_and_names_r_t_and_the_to_form(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    sc = build_scenario(world, box, monkeypatch, target_image_on_box=True)
    d, y = sc.pushes["D"][:12], sc.y[:12]
    before = Snapshot(world, box)

    result = cli(world, "rollback", "--json")
    assert result.exit_code == 10, result.output
    doc = json.loads(result.stdout)
    assert doc["verdict"] == "approve"
    (step,) = _image_steps(doc)
    assert (step["action"], step["risk"], step["container"], step["project"]) == (
        "update",
        "destructive",
        "webapp",
        "webapp",
    )
    assert d in step["reason"] and y in step["reason"]
    assert "bay rollback production --project webapp --to <commit>" in step["reason"]
    assert "a push deployed after the last bay up" in step["reason"]
    before.assert_untouched()

    # The human output shows the same step to the operator.
    text = cli(world, "rollback")
    assert text.exit_code == 10, text.output
    flat = " ".join(text.output.split())
    assert f"the box runs {d}" in flat and f"moves the code back to {y}" in flat
    assert "--to <commit>" in flat
    assert "destructive" in flat and "verdict: approve" in flat
    before.assert_untouched()


def test_plain_rollback_after_pushes_force_goes_on_to_the_old_target(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    sc = build_scenario(world, box, monkeypatch, target_image_on_box=True)
    d = sc.pushes["D"]

    result = cli(world, "rollback", "--force", "--reason", "D is bad and so is C", "--json")
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    assert doc["code_targets"] == {"webapp": {"commit": sc.y[:12], "strict": False}}
    assert box.container("webapp")["commit"] == sc.y[:12]
    assert (doc["commit"], doc["previous_commit"]) == (sc.z, sc.a)
    rec = lock_of(world)["envs"]["production"]
    assert (rec["frozen"], rec["frozen_commit"]) == (True, sc.z)
    assert rec["previous"]["containers"]["webapp"]["commit"] == d[:12]
    assert rec["previous"]["force_reason"] == "D is bad and so is C"


def test_plain_rollback_after_pushes_goes_on_after_bay_approve(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    sc = build_scenario(world, box, monkeypatch, target_image_on_box=True)

    refused = cli(world, "rollback", "--json")
    assert refused.exit_code == 10
    doc = json.loads(refused.stdout)
    assert any("run the same bay rollback again" in n for n in doc["notes"])
    approved = cli(world, "approve", doc["plan_id"], "--reason", "checked with the team")
    assert approved.exit_code == 0, approved.output
    again = cli(world, "rollback", "--json")
    assert again.exit_code == 0, again.output
    assert json.loads(again.stdout)["plan_id"] == doc["plan_id"]
    assert box.container("webapp")["commit"] == sc.y[:12]


def test_plain_rollback_right_after_a_bay_up_has_no_stop(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R is the pin (no push since the last bay up): no step, as before 2.28.0."""
    sc = build_scenario(world, box, monkeypatch, target_image_on_box=True)
    # The pushes never happened: the box runs the pin A.
    _stamp(box, "webapp", sc.a)

    result = cli(world, "rollback", "--json")
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    assert _image_steps(doc) == [] and doc["verdict"] == "auto"
    assert doc["code_targets"] == {"webapp": {"commit": sc.y[:12], "strict": False}}
    assert box.container("webapp")["commit"] == sc.y[:12]
    assert sc.asked == [REPO]  # guard 1 asked the box once, for the target image


def test_target_equal_to_running_needs_no_image_and_no_stop(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T equals R: the box already runs the target. Nothing to ask, nothing to stop."""
    sc = build_scenario(world, box, monkeypatch, target_image_on_box=False)
    for commit in (sc.pushes["D"],):
        sc.drop_image(commit)
    _stamp(box, "webapp", sc.y)  # the box runs Y, and has no image at all

    result = cli(world, "rollback", "--json")
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    assert _image_steps(doc) == []
    assert sc.asked == []  # the box was not asked for a tag


# ── guard 1: the target image must be on the box ──────────────────────────


def test_plain_rollback_with_the_target_image_gone_stops_before_anything_moves(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    sc = build_scenario(world, box, monkeypatch, target_image_on_box=False)
    d, y = sc.pushes["D"][:12], sc.y[:12]
    before = Snapshot(world, box)

    refused = cli(world, "rollback")
    assert refused.exit_code != 0
    message = " ".join(str(refused.exception).split())
    assert f"{REPO}:{y} is not on the box" in message
    assert f"The box runs {d} now" in message
    assert f"Commit tags on the box: {d}" in message
    assert "webapp" in message
    assert f"bay rollback production --project webapp --to {d}" in str(
        getattr(refused.exception, "hint", "")
    )
    before.assert_untouched()

    # --force does not override it: there is no image to go to.
    forced = cli(world, "rollback", "--force", "--reason", "try anyway")
    assert forced.exit_code != 0
    assert f"{REPO}:{y} is not on the box" in str(forced.exception)
    before.assert_untouched()

    as_json = cli(world, "rollback", "--json")
    assert as_json.exit_code != 0
    assert f"{REPO}:{y} is not on the box" in json.loads(as_json.stdout)["error"]
    before.assert_untouched()


def test_guard_1_comes_first_and_names_the_running_code(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With pushed code AND a missing image, the operator gets the image error (with R)."""
    sc = build_scenario(world, box, monkeypatch, target_image_on_box=False)
    refused = cli(world, "rollback", "--json")
    assert refused.exit_code != 0
    assert "steps" not in json.loads(refused.stdout)  # an error, not a plan
    assert sc.pushes["D"][:12] in json.loads(refused.stdout)["error"]


def test_guard_1_unreadable_box_is_refused_as_to_refuses(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    sc = build_scenario(world, box, monkeypatch, target_image_on_box=True)

    def broken(cx: Context, box_env: str, repo: str) -> dict[str, list[str]]:
        raise OSError("no box of production answered")

    monkeypatch.setattr(applymod, "default_tag_lister", broken)
    before = Snapshot(world, box)
    refused = cli(world, "rollback", "--force", "--reason", "x")
    assert refused.exit_code != 0
    assert f"cannot check the box for {REPO}:{sc.y[:12]}" in str(refused.exception)
    before.assert_untouched()


# ── what stays as it was ───────────────────────────────────────────────────


def test_unknown_running_code_keeps_todays_behaviour(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The receipt names no commit (R unknown): no step, no image check, code kept."""
    sc = build_scenario(world, box, monkeypatch, target_image_on_box=False)
    row = box.container("webapp")
    row.pop("commit")
    result = cli(world, "rollback", "--json")
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    assert _image_steps(doc) == []
    assert [k["container"] for k in doc["code_kept"]] == ["webapp"]
    assert sc.asked == []


def test_commit_null_in_the_lock_keeps_code_kept(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    sc = build_scenario(world, box, monkeypatch, target_image_on_box=True)
    raw = lock_of(world)
    raw["envs"]["production"]["previous"]["containers"]["webapp"]["commit"] = None
    lockfile.write(lockfile.lock_path(world["fleet"], "webapp"), raw)
    commit_all(world["fleet"], "no commit for webapp")

    result = cli(world, "rollback", "--json")
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    assert doc["code_targets"] == {}
    assert doc["code_kept"] == [
        {"box": "box-1", "container": "webapp", "reason": applymod.LOCK_NO_COMMIT}
    ]
    assert f"code: kept webapp ({applymod.LOCK_NO_COMMIT})" in doc["notes"]
    assert _image_steps(doc) == [] and sc.asked == []
    assert box.container("webapp")["commit"] == sc.pushes["D"][:12]


def test_rollback_to_is_unchanged(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--to <C>`` after the pushes: no step, no stop. The code goes to C, strictly."""
    sc = build_scenario(world, box, monkeypatch, target_image_on_box=True)
    c = sc.pushes["C"]

    result = cli(world, "rollback", "--to", c[:12], "--json")
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    assert _image_steps(doc) == []
    assert doc["code_targets"] == {"webapp": {"commit": c, "strict": True}}
    assert box.container("webapp")["commit"] == c[:12]
    assert sc.asked == [REPO]


def test_bay_plan_and_bay_up_never_get_the_step(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    sc = build_scenario(world, box, monkeypatch, target_image_on_box=True)
    plan = json.loads(cli(world, "plan", "--remote", "--json").stdout)
    assert _image_steps(plan) == []
    edit_app(world, 'LOG_LEVEL = "debug"', 'LOG_LEVEL = "warn"')
    up = cli(world, "up", "--json")
    assert up.exit_code == 0, up.output
    assert _image_steps(json.loads(up.stdout)) == []
    assert sc.asked == []


# ── a project in the fleet ─────────────────────────────────────────────────


def _step_for(*, in_fleet: bool, pinned: str, target: str, running: list[str]) -> list[Any]:
    return planmod.rollback_pushed_steps(
        project="webapp",
        env="production",
        in_fleet=in_fleet,
        pinned_commit=pinned,
        targets={"webapp": target},
        running={"webapp": running},
    )


def test_the_condition_for_an_app_repo_project_and_a_fleet_project() -> None:
    pin, t, r = "a" * 40, "b" * 12, "c" * 12
    # App repo: R is neither the pin nor T.
    assert len(_step_for(in_fleet=False, pinned=pin, target=t, running=[r])) == 1
    assert _step_for(in_fleet=False, pinned=pin, target=t, running=[pin[:12]]) == []
    assert _step_for(in_fleet=False, pinned=pin, target=t, running=[t]) == []
    # Fleet: the pin is a fleet commit. R is not T: the step, whatever the pin.
    assert len(_step_for(in_fleet=True, pinned=pin, target=t, running=[r])) == 1
    assert len(_step_for(in_fleet=True, pinned=pin, target=t, running=[pin[:12]])) == 1
    assert _step_for(in_fleet=True, pinned=pin, target=t, running=[t]) == []
    # R unknown: no row, no step.
    assert _step_for(in_fleet=False, pinned=pin, target=t, running=[]) == []
    (step,) = _step_for(in_fleet=True, pinned=pin, target=t, running=[r])
    assert (step["kind"], step["action"], step["risk"]) == ("image", "update", "destructive")
    assert not BANNED.search(step["reason"])


def test_a_project_in_the_fleet_stops_when_r_is_not_t(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The pin of a fleet project is a fleet commit: any R that is not T needs a yes."""
    from test_plan_up import STATUS_TOML

    repo = "app/status"
    path = world["fleet"] / "projects" / "status" / "bay.toml"
    path.parent.mkdir()
    toml = STATUS_TOML.replace('image = "ghcr.io/acme/status:1"\n', "")
    path.write_text(toml + f'\n[build]\nrepo = "{world["remote"]}"\n')
    commit_all(world["fleet"], "add status")
    on_box: set[str] = set()

    def stamp(commit: str) -> None:
        on_box.add(commit[:12])
        row = box.container("status")
        row["image"] = f"{repo}:{commit[:12]}"
        _stamp_plain(box, "status", commit)

    def lister(cx: Context, box_env: str, image: str) -> dict[str, list[str]]:
        return {"box-1": sorted(on_box)}

    monkeypatch.setattr(applymod, "default_tag_lister", lister)

    def run(*args: str) -> Any:
        return cli(world, *args, "--project", "status", cwd=tmp_path)

    assert run("up", "--json").exit_code == 0
    stamp("1" * 40)  # code Y runs under the first fleet pin
    path.write_text(path.read_text().replace('MODE = "one"', 'MODE = "two"'))
    commit_all(world["fleet"], "status two")
    assert run("up", "--json").exit_code == 0  # the lock records Y
    previous = json.loads(
        json.dumps(
            lockfile.read(lockfile.lock_path(world["fleet"], "status"))["envs"]["production"][
                "previous"
            ]
        )
    )
    assert previous["containers"]["status"]["commit"] == "1" * 12
    stamp("2" * 40)  # a push deployed code D

    refused = run("rollback", "--json")
    assert refused.exit_code == 10, refused.output
    (step,) = _image_steps(json.loads(refused.stdout))
    assert step["container"] == "status" and step["risk"] == "destructive"
    assert "2" * 12 in step["reason"] and "1" * 12 in step["reason"]
    assert "--project status --to <commit>" in step["reason"]

    forced = run("rollback", "--force", "--reason", "D is bad", "--json")
    assert forced.exit_code == 0, forced.output
    assert json.loads(forced.stdout)["code_targets"] == {
        "status": {"commit": "1" * 12, "strict": False}
    }
