"""Claim, remove, adopt and init: the audit fixes P2-15 to P2-19, P2-02 (part b), P2-11 (part b).

Uses the fake box and the fleet of test_plan_up, and the two machines of
test_fleet_sync. No network, no SSH, no Ansible.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_fleet_sync import lock_at, machines, up_at  # noqa: E402,F401  (machines is a fixture)
from test_plan_up import (  # noqa: E402,F401  (fixtures are used by name)
    BUILD_SHOP_TOML,
    STATUS_TOML,
    TWO_BOX_ENVS,
    TWO_BOXES,
    VOLUME_MOUNT,
    FakeBox,
    _adopt,
    _approve_and_up,
    _git_identity,
    _moving_app,
    _remove_json,
    _said,
    _shop,
    _shop_lock,
    box,
    cli,
    commit_all,
    cx_of,
    do_up,
    edit_app,
    fake_host,
    git,
    lock_of,
    project,
    world,
)

from bay_cli import apply as applymod  # noqa: E402
from bay_cli import fleetsync, gitrepo, lockfile, reposource  # noqa: E402
from bay_cli import plan as planmod  # noqa: E402
from bay_cli import remove as removemod  # noqa: E402
from bay_cli.context import Context  # noqa: E402
from bay_cli.errors import BayError  # noqa: E402
from bay_cli.fleet import GENERATED_SERVICES  # noqa: E402
from bay_cli.project_init import init_project  # noqa: E402

#: Not a secret: a marker that must never show up in a lock, a commit or an output.
MARK = "marker-that-must-not-leak"


# ── P2-15: bay remove --env never deletes an env that bay.toml still declares ─

STAGING = '\n[deploy.staging]\ndomain = "status-staging.example.com"\n'


def _status_with_staging(world: dict[str, Path], tmp_path: Path) -> tuple[Path, Path]:
    """``status`` runs in production and staging, but the lock names only staging."""
    fleet = world["fleet"]
    path = fleet / "projects" / "status" / "bay.toml"
    path.parent.mkdir()
    path.write_text(STATUS_TOML + STAGING)
    commit_all(fleet, "add status")
    anywhere = tmp_path / "anywhere"
    anywhere.mkdir()
    for env in ("production", "staging"):
        done = cli(world, "up", env, "--project", "status", "--json", cwd=anywhere)
        assert done.exit_code == 0, _said(done)
    raw = lock_at(fleet, "status")
    assert set(raw["envs"]) == {"production", "staging"}
    del raw["envs"]["production"]
    lockfile.write(lockfile.lock_path(fleet, "status"), raw)
    path.write_text(STATUS_TOML)
    commit_all(fleet, "no staging any more")
    return path, anywhere


def _compiled_names(world: dict[str, Path]) -> set[str]:
    with planmod.compiled_fleet(cx_of(world)) as comp:
        assert comp.result is not None, comp.errors
        return set(planmod._entries(comp.result.data()))


def test_remove_env_keeps_the_folder_while_bay_toml_declares_another_env(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    path, anywhere = _status_with_staging(world, tmp_path)
    result, plan = _remove_json(world, "status", "--env", "staging", cwd=anywhere)
    assert result.exit_code == 10, plan["blockers"]
    done = _approve_and_up(world, plan, cwd=anywhere)
    assert done.exit_code == 0, _said(done)
    doc = json.loads(done.stdout)
    assert doc["result"] == "ok" and doc["confirmed"] == ["staging"]
    assert doc["lock_removed"] is False and doc["removed_files"] == []
    # The folder stays, and the lock no longer names the removed env.
    assert path.is_file()
    assert lock_at(world["fleet"], "status")["envs"] == {}
    assert any("projects/status/ stays" in n and "production" in n for n in doc["notes"])
    # The next compile still holds production, so no bay up removes it.
    names = _compiled_names(world)
    assert "status" in names and "status-staging" not in names
    assert git(world["fleet"], "status", "--porcelain") == ""

    # A later remove of the rest of the project deletes the folder.
    result, plan = _remove_json(world, "status", cwd=anywhere)
    assert result.exit_code == 10, plan["blockers"]
    done = _approve_and_up(world, plan, cwd=anywhere)
    assert done.exit_code == 0, _said(done)
    assert json.loads(done.stdout)["lock_removed"] is True
    assert not path.parent.exists()


def test_remove_env_keeps_the_folder_when_the_pinned_bay_toml_cannot_be_read(
    world: dict[str, Path], tmp_path: Path, box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, anywhere = _status_with_staging(world, tmp_path)
    _, plan = _remove_json(world, "status", "--env", "staging", cwd=anywhere)
    monkeypatch.setattr(removemod, "_declared_envs", lambda *_a: None)
    done = _approve_and_up(world, plan, cwd=anywhere)
    assert done.exit_code == 0, _said(done)
    doc = json.loads(done.stdout)
    assert path.is_file() and doc["lock_removed"] is False
    assert any("projects/status/ stays" in n and "cannot read" in n for n in doc["notes"])


def test_declared_envs_reads_the_pin(world: dict[str, Path], box: FakeBox) -> None:
    do_up(world)
    proj = project(world)
    assert removemod._declared_envs(proj, proj.lock["commit"]) == {"production"}
    assert removemod._declared_envs(proj, "0" * 40) is None
    assert removemod._declared_envs(proj, None) is None


# ── P2-02 b: bay remove takes the allowlist change from the compile diff ─────


def test_remove_does_not_compare_the_allowlist_with_git_head(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    do_up(world)

    def gone(*_a: Any, **_k: Any) -> None:
        raise AssertionError("bay remove must not call tailnet_step")

    monkeypatch.setattr(planmod, "tailnet_step", gone, raising=False)
    result, plan = _remove_json(world, "webapp")
    assert result.exit_code == 10 and plan["blockers"] == []


def test_a_tailnet_step_of_the_compile_diff_blocks_the_remove(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    do_up(world)
    real = planmod.diff_steps

    def with_allowlist(*args: Any, **kw: Any) -> list[dict[str, Any]]:
        step = planmod._step("tailnet", "update", "shared", "the allowlist", resource="allowlist")
        others = [s for s in real(*args, **kw) if s["kind"] != "tailnet"]
        return [*others, step]

    monkeypatch.setattr(planmod, "diff_steps", with_allowlist)
    result, plan = _remove_json(world, "webapp")
    assert result.exit_code == 20
    assert any("(tailnet allowlist update)" in b for b in plan["blockers"])


def test_an_uncommitted_allowlist_edit_still_blocks_the_remove(
    world: dict[str, Path], box: FakeBox
) -> None:
    do_up(world)
    toml = world["fleet"] / "bay.fleet.toml"
    toml.write_text(toml.read_text().replace("100.64.0.0/10", "0.0.0.0/0"))
    result, plan = _remove_json(world, "webapp")
    assert result.exit_code == 20 and plan["verdict"] == "blocked"


# ── P2-11 b: the claim names every box it deploys ────────────────────────────


def _spy_claim(
    monkeypatch: pytest.MonkeyPatch, box: FakeBox, fleet: Path, *, fail: bool = False
) -> list[dict[str, Any]]:
    """Deploy as the fake box does, and keep each webapp record as the deploy saw it."""
    seen: list[dict[str, Any]] = []
    real = box.deploy

    def deploy(cx: Context, box_env: str, **kw: Any) -> None:
        seen.append(json.loads(json.dumps(lock_at(fleet, "webapp")["envs"]["production"])))
        real(cx, box_env, **kw)
        if fail:
            raise BayError("the deploy failed on the box")

    monkeypatch.setattr(applymod, "default_deploy", deploy)
    return seen


def test_the_claim_names_its_boxes_and_the_settled_record_does_not(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _spy_claim(monkeypatch, box, world["fleet"])
    do_up(world)
    assert [r["result"] for r in seen] == ["pending"]
    assert seen[0]["claimed_boxes"] == ["box-1"]
    record = lock_of(world)["envs"]["production"]
    assert record["result"] == "ok"
    assert not {"claimed_boxes", "claimed_by"} & set(record)


def test_a_failed_up_drops_the_claimed_boxes(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    _spy_claim(monkeypatch, box, world["fleet"], fail=True)
    with pytest.raises(applymod.DeployFailed):
        do_up(world)
    record = lock_of(world)["envs"]["production"]
    assert record["result"] == "failed" and "claimed_boxes" not in record


def test_a_move_between_box_envs_claims_the_old_box_too(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet = world["fleet"]
    (fleet / "bay.fleet.toml").write_text(TWO_BOX_ENVS)
    (fleet / "hosts" / "edge").write_text(f"[edge]\n{fake_host('box-2')}\n")
    edge = fleet / "group_vars" / "edge"
    edge.mkdir()
    shutil.copy2(fleet / "group_vars" / "production" / "secrets.yml", edge)
    commit_all(fleet, "two box envs")
    edit_app(world, 'needs = ["postgres"]\n', "")
    edit_app(world, VOLUME_MOUNT, "")
    do_up(world, force=True, reason="two box envs")
    edit_app(world, "[deploy.production]\n", '[deploy.production]\nbox = "box-2"\n')
    seen = _spy_claim(monkeypatch, box, fleet)
    do_up(world, force=True, reason="move it")
    assert box.deploys[-2:] == ["edge", "production"]
    # half_boxes stays cut to the new box env; claimed_boxes names both.
    assert seen[0]["half_boxes"] == ["box-2"]
    assert seen[0]["claimed_boxes"] == ["box-1", "box-2"]
    assert "claimed_boxes" not in lock_of(world)["envs"]["production"]


def test_a_remove_claims_every_box_of_its_box_env(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    (world["fleet"] / "bay.fleet.toml").write_text(TWO_BOXES)
    commit_all(world["fleet"], "two boxes")
    do_up(world, force=True, reason="two boxes")
    _, plan = _remove_json(world, "webapp")
    assert plan["blockers"] == []
    seen = _spy_claim(monkeypatch, box, world["fleet"], fail=True)
    failed = _approve_and_up(world, plan)
    assert failed.exit_code == 1, _said(failed)
    # The remove deploys the whole box env.
    assert seen[0]["result"] == "pending" and seen[0]["claimed_boxes"] == ["box-1", "box-2"]
    record = lock_of(world)["envs"]["production"]
    assert record["result"] == "failed" and "claimed_boxes" not in record


def test_the_lock_schema_takes_claimed_boxes() -> None:
    raw = lockfile.new_lock("shop", repo=None)
    raw["envs"]["production"] = {"box": "eu", "result": "pending", "claimed_boxes": ["eu", "na"]}
    assert lockfile.problems(raw) == []
    for bad in ([], ["eu", "eu"], ["Not A Box"], "eu"):
        raw["envs"]["production"]["claimed_boxes"] = bad
        assert lockfile.problems(raw), bad


# ── P2-16: a claim that may be on the remote is never undone ─────────────────


def _claim_repo(tmp_path: Path) -> tuple[Path, Path, str, str]:
    """``(clone, bare remote, commit before the run, claim commit)``."""
    origin, a = tmp_path / "origin.git", tmp_path / "a"
    git(tmp_path, "init", "-q", "--bare", str(origin))
    git(tmp_path, "clone", "-q", str(origin), str(a))
    (a / "lock").write_text("1\n")
    before = commit_all(a, "one")
    git(a, "push", "-q", "-u", "origin", "main")
    (a / "lock").write_text("2\n")
    return a, origin, before, commit_all(a, "claim")


def _claim(a: Path, commit: str, before: str) -> pytest.ExceptionInfo[fleetsync.SyncError]:
    undo = fleetsync.Undo(before=before, restore=["lock"])
    with pytest.raises(fleetsync.SyncError) as err:
        fleetsync.claim(a, commit, undo, again="bay up x", say=print)
    return err


@pytest.mark.parametrize("timed_out", [False, True], ids=["push_worked", "push_timed_out"])
def test_claim_is_kept_when_bay_cannot_tell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timed_out: bool
) -> None:
    a, origin, before, commit = _claim_repo(tmp_path)
    real = gitrepo._run

    def run(repo: Path, *args: str, **kw: Any) -> subprocess.CompletedProcess[str] | None:
        if args[0] == "fetch":
            return subprocess.CompletedProcess(args, 128, "", "fatal: could not resolve host")
        done = real(repo, *args, **kw)
        return None if args[0] == "push" and timed_out else done

    monkeypatch.setattr(gitrepo, "_run", run)
    exc = _claim(a, commit, before).value
    assert git(origin, "rev-parse", "main") == commit
    # Nothing is undone: another machine may see this claim already.
    assert git(a, "rev-parse", "HEAD") == commit and (a / "lock").read_text() == "2\n"
    text = str(exc)
    assert "Bay cannot tell if fleet commit" in text and "could not resolve host" in text
    assert "undone" not in text
    assert f"git -C {a} branch -r --contains {commit[:12]}" in text
    assert f"git -C {a} reset --keep {before[:12]}" in text
    assert (exc.reason, exc.exit_code) == ("remote_unreachable", 41)
    assert exc.claim_unknown is True and exc.undo_failed is None
    assert exc.next_cmd == "bay up x" and exc.box_touched is False


def test_claim_is_undone_when_the_push_failed_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, origin, before, commit = _claim_repo(tmp_path)
    origin.rename(tmp_path / "away.git")
    exc = _claim(a, commit, before).value
    assert git(a, "rev-parse", "HEAD") == before and (a / "lock").read_text() == "1\n"
    assert "The fleet commit of this run is undone." in str(exc)
    assert exc.claim_unknown is False and exc.undo_failed == []


def test_up_says_cannot_tell_once_and_the_next_up_repairs(
    machines: dict[str, Path],  # noqa: F811
    box: FakeBox,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    m = machines
    real_push, real_fetch = fleetsync.push_upstream, fleetsync._fetch
    pushed: list[bool] = []

    def push(repo: Path) -> tuple[bool, str | None]:
        pushed.append(True)
        return real_push(repo)

    def fetch(repo: Path, *, timeout: int = 60) -> str | None:
        return "git fetch timed out" if pushed else real_fetch(repo, timeout=timeout)

    monkeypatch.setattr(fleetsync, "push_upstream", push)
    monkeypatch.setattr(fleetsync, "_fetch", fetch)
    with pytest.raises(fleetsync.SyncError) as err:
        up_at(m, "a", "webapp")
    assert box.deploys == []
    head = git(m["a"], "rev-parse", "HEAD")
    assert git(m["remote"], "rev-parse", "main") == head
    assert lock_at(m["a"], "webapp")["envs"]["production"]["result"] == "pending"
    assert "Bay cannot tell if fleet commit" in str(err.value)
    # The unwind did not run a second time with its own text.
    said = capsys.readouterr().err
    assert "STOPPED" not in said and "putting the fleet back" not in said

    monkeypatch.setattr(fleetsync, "push_upstream", real_push)
    monkeypatch.setattr(fleetsync, "_fetch", real_fetch)
    assert up_at(m, "a", "webapp")["result"] == "ok"


# ── P2-17: bay rollback --data keep ──────────────────────────────────────────


def test_rollback_over_a_box_move_takes_data_keep(world: dict[str, Path], box: FakeBox) -> None:
    _moving_app(world)
    do_up(world, data="keep", force=True, reason="move it")
    assert lock_of(world)["envs"]["production"]["box"] == "box-2"

    with pytest.raises(applymod.Refused, match="--data keep"):
        applymod.rollback(project(world), planmod.PlanOptions(), force=True, reason="x")
    with pytest.raises(BayError, match="deferred"):
        applymod.rollback(
            project(world), planmod.PlanOptions(data="move"), force=True, reason="x"
        )
    assert lock_of(world)["envs"]["production"]["box"] == "box-2"

    done = applymod.rollback(
        project(world), planmod.PlanOptions(data="keep"), force=True, reason="x"
    )
    assert done["result"] == "ok"
    assert lock_of(world)["envs"]["production"]["box"] == "box-1"


# ── P2-18: bay adopt takes the run lock and the sync gate ────────────────────

_HOLD = """
import sys
from pathlib import Path
from bay_cli import fleetsync
with fleetsync.run_lock(Path(sys.argv[1]), "up", "production"):
    print("ready", flush=True)
    sys.stdin.read()
"""


def _fleet_remote(world: dict[str, Path], tmp_path: Path) -> tuple[Path, Path]:
    """``(bare remote, clone of another machine)`` of the world fleet."""
    remote, other = tmp_path / "fleet-remote.git", tmp_path / "other-machine"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(world["fleet"], "remote", "add", "origin", str(remote))
    git(world["fleet"], "push", "-q", "-u", "origin", "main")
    git(tmp_path, "clone", "-q", str(remote), str(other))
    return remote, other


def test_adopt_is_refused_while_another_run_holds_the_lock(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    shop = _shop(world, tmp_path)
    fleet = world["fleet"]
    heads = [git(fleet, "rev-parse", "HEAD"), git(shop["app"], "rev-parse", "HEAD")]
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLD, str(fleet)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "ready"
        result = _adopt(world, shop)
    finally:
        holder.communicate("")
    assert isinstance(result.exception, fleetsync.SyncError), _said(result)
    assert result.exception.reason == "fleet_busy" and result.exception.exit_code == 43
    assert [git(fleet, "rev-parse", "HEAD"), git(shop["app"], "rev-parse", "HEAD")] == heads
    assert not (shop["app"] / "bay.toml").exists()


def test_adopt_fast_forwards_a_fleet_that_is_behind(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    shop = _shop(world, tmp_path)
    _, other = _fleet_remote(world, tmp_path)
    (other / "README.md").write_text("theirs\n")
    theirs = commit_all(other, "theirs")
    git(other, "push", "-q", "origin", "main")
    # --check pulls nothing, and it says that the fleet is behind.
    head = git(world["fleet"], "rev-parse", "HEAD")
    checked = _adopt(world, shop, "--check", "--json")
    assert checked.exit_code == 0, _said(checked)
    assert any("1 commit(s) behind" in n for n in json.loads(checked.stdout)["notes"])
    assert git(world["fleet"], "rev-parse", "HEAD") == head

    result = _adopt(world, shop)
    assert result.exit_code == 0, _said(result)
    assert git(world["fleet"], "rev-parse", "HEAD~1") == theirs


@pytest.mark.parametrize("args", [(), ("--check",)], ids=["adopt", "check"])
def test_adopt_refuses_a_diverged_fleet(
    world: dict[str, Path], tmp_path: Path, box: FakeBox, args: tuple[str, ...]
) -> None:
    shop = _shop(world, tmp_path)
    _, other = _fleet_remote(world, tmp_path)
    (other / "README.md").write_text("theirs\n")
    commit_all(other, "theirs")
    git(other, "push", "-q", "origin", "main")
    (world["fleet"] / "NOTES.md").write_text("mine\n")
    head = commit_all(world["fleet"], "mine")
    result = _adopt(world, shop, *args)
    assert isinstance(result.exception, fleetsync.SyncError), _said(result)
    assert result.exception.reason == "diverged"
    assert git(world["fleet"], "rev-parse", "HEAD") == head
    assert not (shop["app"] / "bay.toml").exists()


@pytest.mark.parametrize("word", ["pending", "failed"])
def test_adopt_refuses_an_unsettled_env(
    world: dict[str, Path], tmp_path: Path, box: FakeBox, word: str
) -> None:
    shop = _shop(world, tmp_path)
    raw = _shop_lock(world)
    raw["envs"]["production"]["result"] = word
    lockfile.write(lockfile.lock_path(world["fleet"], "shop"), raw)
    head = commit_all(world["fleet"], f"shop is {word}")
    result = _adopt(world, shop)
    assert isinstance(result.exception, BayError), _said(result)
    assert f"result {word}" in str(result.exception)
    assert git(world["fleet"], "rev-parse", "HEAD") == head
    assert not (shop["app"] / "bay.toml").exists()


def test_a_failed_fleet_commit_puts_the_fleet_back(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    shop = _shop(world, tmp_path)
    fleet = world["fleet"]
    head = git(fleet, "rev-parse", "HEAD")
    before = {p: (fleet / p).read_bytes() for p in gitrepo.tracked_files(fleet, ".")}
    hook = fleet / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho 'no commits today' >&2\nexit 1\n")
    hook.chmod(0o755)
    result = _adopt(world, shop)
    assert isinstance(result.exception, BayError), _said(result)
    assert "the fleet commit failed" in str(result.exception)
    assert git(fleet, "rev-parse", "HEAD") == head
    assert git(fleet, "status", "--porcelain") == ""
    assert {p: (fleet / p).read_bytes() for p in gitrepo.tracked_files(fleet, ".")} == before
    assert "git reset --soft HEAD~1" in str(result.exception.hint)

    # Undo the app commit as the hint says, and the adopt works once the cause is gone.
    hook.unlink()
    git(shop["app"], "reset", "-q", "--hard", "HEAD~1")
    assert _adopt(world, shop).exit_code == 0


# ── P2-19: no token of the origin URL in the lock ────────────────────────────

ORIGIN = f"https://x-access-token:{MARK}@git.example.com/acme/shop.git"
CLEAN = "https://git.example.com/acme/shop.git"


@pytest.mark.parametrize(
    ("url", "stored"),
    [
        (ORIGIN, CLEAN),
        (f"https://{MARK}@git.example.com/acme/shop.git", CLEAN),
        (f"HTTP://user:{MARK}@git.example.com:8080/a.git", "HTTP://git.example.com:8080/a.git"),
        # An "@" in the password: everything up to the last one is the user part.
        (f"https://user:a@{MARK}@git.example.com/acme/shop.git", CLEAN),
        (f"ssh://git:{MARK}@git.example.com:22/a.git", "ssh://git@git.example.com:22/a.git"),
        # Nothing to strip.
        (CLEAN, CLEAN),
        ("https://git.example.com/acme/v@2", "https://git.example.com/acme/v@2"),
        ("ssh://git@git.example.com/acme/shop.git", "ssh://git@git.example.com/acme/shop.git"),
        ("git@git.example.com:acme/shop.git", "git@git.example.com:acme/shop.git"),
        ("/srv/git/shop.git", "/srv/git/shop.git"),
        ("file:///srv/git/shop.git", "file:///srv/git/shop.git"),
    ],
)
def test_strip_credentials(url: str, stored: str) -> None:
    assert reposource.strip_credentials(url) == stored
    assert reposource.same_repo(url, stored)


def _init_fleet(tmp_path: Path) -> Context:
    fleet = tmp_path / "init-fleet"
    fleet.mkdir()
    (fleet / "bay.fleet.toml").write_text(
        'name = "demo"\nformat = 2\ndefault_box = "main"\ndefault_domain = "example.com"\n'
        'primary_env = "production"\n\n[boxes.main]\nenv = "production"\n'
    )
    (fleet / ".gitignore").write_text(".bay-cache/\n")
    git(fleet, "init", "-q")
    commit_all(fleet, "fleet init")
    return Context._from_fleet_path(fleet, "test")


@pytest.mark.parametrize("drafted", [True, False], ids=["draft", "existing_bay_toml"])
def test_init_leaves_the_token_out(tmp_path: Path, drafted: bool) -> None:
    cx = _init_fleet(tmp_path)
    repo = tmp_path / "shop"
    repo.mkdir()
    (repo / "Dockerfile").write_text("FROM alpine\nEXPOSE 8080\n")
    if not drafted:
        (repo / "bay.toml").write_text(
            'name = "shop"\nfleet = "demo"\nport = 8080\n\n[access]\nmode = "public"\n\n'
            '[deploy.production]\nbox = "main"\ndomain = "shop.example.com"\n'
        )
    git(repo, "init", "-q")
    git(repo, "remote", "add", "origin", ORIGIN)
    commit_all(repo, "app")
    result = init_project(cx, repo)
    assert result["drafted"] is drafted and result["repo"] == CLEAN
    lock = lockfile.lock_path(cx.fleet_root, "shop")
    assert json.loads(lock.read_text())["repo"] == CLEAN
    warning = next(w for w in result["warnings"] if "user part" in w)
    assert "credential helper" in warning
    assert MARK not in json.dumps(result) + lock.read_text()
    assert MARK not in git(cx.fleet_root, "log", "-p", "--all")
    # The checkout with the token in its origin is still the repo of the lock.
    assert reposource.checkout_for(repo, CLEAN) is not None


def test_init_keeps_an_ssh_origin_as_it_is(tmp_path: Path) -> None:
    cx = _init_fleet(tmp_path)
    repo = tmp_path / "shop"
    repo.mkdir()
    (repo / "Dockerfile").write_text("FROM alpine\nEXPOSE 8080\n")
    git(repo, "init", "-q")
    git(repo, "remote", "add", "origin", "git@git.example.com:acme/shop.git")
    commit_all(repo, "app")
    result = init_project(cx, repo)
    assert result["repo"] == "git@git.example.com:acme/shop.git"
    assert result["warnings"] == []


@pytest.mark.parametrize("args", [(), ("--json",)], ids=["text", "json"])
def test_adopt_leaves_the_token_out(
    world: dict[str, Path], tmp_path: Path, box: FakeBox, args: tuple[str, ...]
) -> None:
    shop = _shop(world, tmp_path)
    git(shop["app"], "remote", "set-url", "origin", ORIGIN)
    result = _adopt(world, shop, *args)
    assert result.exit_code == 0, _said(result)
    assert _shop_lock(world)["repo"] == CLEAN
    said = _said(result)
    assert MARK not in said
    assert "credential helper" in " ".join(result.stderr.split())
    assert MARK not in git(world["fleet"], "log", "-p", "--all")
    assert MARK not in git(shop["app"], "log", "-p", "--all")
    assert git(world["fleet"], "log", "-1", "--format=%s") == f"bay: adopt shop into {CLEAN}"


def test_adopt_keeps_a_stored_repo_url_but_prints_no_token(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    """An older Bay stored the token: the build URL must not change, but Bay says so."""
    shop = _shop(world, tmp_path, toml=BUILD_SHOP_TOML)
    raw = _shop_lock(world)
    raw["repo"] = ORIGIN
    lockfile.write(lockfile.lock_path(world["fleet"], "shop"), raw)
    commit_all(world["fleet"], "a lock from an older bay init")
    git(shop["app"], "remote", "set-url", "origin", CLEAN)
    result = _adopt(world, shop, "--json")
    assert result.exit_code == 0, _said(result)
    assert _shop_lock(world)["repo"] == ORIGIN
    assert MARK not in _said(result)
    assert "revoke" in result.stderr
    assert MARK not in git(world["fleet"], "log", "-1", "--format=%B")


def test_a_cache_problem_prints_no_token(tmp_path: Path) -> None:
    url = f"file://user:{MARK}@/{tmp_path}/no-such-repo.git"
    (tmp_path / "fleet").mkdir()
    _, problem = reposource.ensure_cache(tmp_path / "fleet", url, fetch=False)
    assert problem is not None and MARK not in problem.split(": ")[0]


def test_services_file_is_untouched_by_the_adopt_gate(
    world: dict[str, Path], tmp_path: Path, box: FakeBox
) -> None:
    """The gate runs before anything is written: a refusal leaves every fleet byte."""
    shop = _shop(world, tmp_path)
    services = world["fleet"] / GENERATED_SERVICES
    before = services.read_bytes()
    (world["fleet"] / "scratch.yml").write_text(yaml.safe_dump({"a": 1}))
    result = _adopt(world, shop)
    assert isinstance(result.exception, fleetsync.SyncError), _said(result)
    assert result.exception.reason == "dirty" and "scratch.yml" in str(result.exception)
    assert services.read_bytes() == before
    assert not (shop["app"] / "bay.toml").exists()
