"""Tests for Bay v3 P1 control-plane, performance, --json unification, and reliability."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import typer
from typer.testing import CliRunner

sys.path.insert(0, str(Path(__file__).resolve().parent))

from bay_cli import agent_skill, ansible, bay_toml, compat, fleet, fleetsync, lockfile, receipts
from bay_cli import apply as applymod
from bay_cli import plan as planmod
from bay_cli import scope as scopemod
from bay_cli.cli import app
from bay_cli.commands import compile_cmd, import_cmd, project_cmd, validate, vault
from bay_cli.console import output as console_output
from bay_cli.context import Context
from bay_cli.errors import BayError
from bay_cli.utils.atomic import atomic_write_text
from helpers import typer_ctx


@pytest.fixture(autouse=True)
def _reset_console_json_mode() -> Any:
    prev = console_output.is_json_mode()
    prev_msgs = console_output.drain_messages()
    console_output.set_json_mode(False)
    try:
        yield
    finally:
        console_output.drain_messages()
        console_output._message_buffer.extend(prev_msgs)
        console_output.set_json_mode(prev)


# ── 1. Unified --json contract ───────────────────────────────────────────────


def test_want_json_combines_local_and_global_flags() -> None:
    console_output.set_json_mode(False)
    assert console_output.want_json(False) is False
    assert console_output.want_json(True) is True
    console_output.set_json_mode(True)
    assert console_output.want_json(False) is True
    assert console_output.want_json(True) is True


def test_json_error_always_includes_ok_false(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(typer.Exit) as exc_info:
        project_cmd._json_error(BayError("boom", hint="fix it"), {"reason": "bad"})
    assert exc_info.value.exit_code == 1
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] is False
    assert doc["error"] == "boom"
    assert doc["hint"] == "fix it"
    assert doc["code"] == "VALIDATION_ERROR"
    assert doc["reason"] == "bad"


def test_init_json_emits_structured_error_both_global_and_local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fleet_dir = tmp_path / "myfleet"
    fleet_dir.mkdir()
    (fleet_dir / "bay.fleet.toml").write_text('name = "myfleet"\n')
    monkeypatch.chdir(fleet_dir)
    runner = CliRunner()

    # Local --json
    res_local = runner.invoke(app, ["init", "--json"])
    assert res_local.exit_code != 0
    doc_local = json.loads(res_local.stdout)
    assert doc_local["ok"] is False
    assert "fleet folder" in doc_local["error"]

    # Global --json
    res_global = runner.invoke(app, ["--json", "init"])
    assert res_global.exit_code != 0
    doc_global = json.loads(res_global.stdout)
    assert doc_global["ok"] is False
    assert "fleet folder" in doc_global["error"]


def test_approve_json_local_and_global(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fleet_dir = tmp_path / "myfleet"
    fleet_dir.mkdir()
    (fleet_dir / "bay.fleet.toml").write_text('name = "myfleet"\n')
    cx = Context.for_fleet_root(fleet_dir)
    plan: dict[str, Any] = {
        "plan_version": 1,
        "plan_id": "",
        "plan_sha256": "",
        "created_at": "2026-01-01T00:00:00Z",
        "project": "demo",
        "env": "production",
        "box": "box-1",
        "box_env": "production",
        "fleet": {"name": "myfleet", "commit": "a" * 40, "dirty": False, "behind": 0},
        "wanted": {"commit": "b" * 40, "toml_sha256": "c" * 64, "dirty": False},
        "pinned": {"commit": None, "lock_sha256": None},
        "running": {"checked": False, "receipt_sha256": None, "boxes": []},
        "box_checked": False,
        "box_prediction": None,
        "steps": [],
        "unsupported": [],
        "missing_secrets": [],
        "blockers": [],
        "notes": [],
        "verdict": "approve",
        "exit_code": 10,
        "approval": None,
        "stale": [],
    }
    sha = planmod.body_sha256(plan)
    plan["plan_sha256"] = sha
    plan["plan_id"] = sha[:12]
    planmod.save(cx, plan)

    runner = CliRunner()
    # Local --json
    r1 = runner.invoke(
        app, ["--fleet", str(fleet_dir), "approve", plan["plan_id"], "--reason", "backed up", "--json"]
    )
    assert r1.exit_code == 0, r1.output
    d1 = json.loads(r1.stdout)
    assert d1["ok"] is True
    assert d1["plan_id"] == plan["plan_id"]
    assert d1["reason"] == "backed up"
    assert d1["plan_sha256"] == sha

    # Global --json
    r2 = runner.invoke(
        app, ["--json", "--fleet", str(fleet_dir), "approve", plan["plan_id"], "--reason", "second ok"]
    )
    assert r2.exit_code == 0, r2.output
    d2 = json.loads(r2.stdout)
    assert d2["ok"] is True
    assert d2["reason"] == "second ok"

    # Error path in --json (missing reason)
    r3 = runner.invoke(app, ["--fleet", str(fleet_dir), "approve", plan["plan_id"], "--json"])
    assert r3.exit_code != 0
    d3 = json.loads(r3.stdout)
    assert d3["ok"] is False
    assert "reason" in d3["error"]


def test_compile_json_and_check_json(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "minfleet"
    (fleet_dir / "projects" / "hello").mkdir(parents=True)
    (fleet_dir / "group_vars" / "all").mkdir(parents=True)
    (fleet_dir / "bay.fleet.toml").write_text(
        'name = "minfleet"\nformat = 2\ndefault_box = "box1"\ndefault_domain = "example.invalid"\n\n'
        '[boxes.box1]\nenv = "production"\n'
    )
    (fleet_dir / "projects" / "hello" / "bay.toml").write_text(
        'name = "hello"\nfleet = "minfleet"\nimage = "nginx:1.27"\nport = 80\nhealth = "none"\n\n'
        '[access]\nmode = "public"\n\n'
        '[deploy.production]\nbox = "box1"\n'
    )
    runner = CliRunner()

    # --check --json when services.yml does not exist -> exit 1 with diff
    chk1 = runner.invoke(app, ["compile", "--fleet", str(fleet_dir), "--working-tree", "--check", "--json"])
    assert chk1.exit_code == 1, chk1.output
    d_chk1 = json.loads(chk1.stdout)
    assert d_chk1["ok"] is False and d_chk1["changed"] is True and d_chk1["written"] is False
    assert "hello" in d_chk1["diff"]

    # Write with global --json
    wr = runner.invoke(app, ["--json", "compile", "--fleet", str(fleet_dir), "--working-tree"])
    assert wr.exit_code == 0, wr.output
    d_wr = json.loads(wr.stdout)
    assert d_wr["ok"] is True and d_wr["written"] is True and d_wr["services"] >= 1

    # --check --json when up to date -> exit 0
    chk2 = runner.invoke(app, ["compile", "--fleet", str(fleet_dir), "--working-tree", "--check", "--json"])
    assert chk2.exit_code == 0, chk2.output
    d_chk2 = json.loads(chk2.stdout)
    assert d_chk2["ok"] is True and d_chk2["changed"] is False


def test_import_json_error_and_validate_local_json(tmp_path: Path) -> None:
    runner = CliRunner()
    # bay import --json on nonexistent fleet emits structured error
    r_imp = runner.invoke(app, ["import", "--fleet", str(tmp_path / "missing"), "--json"])
    assert r_imp.exit_code != 0
    d_imp = json.loads(r_imp.stdout)
    assert d_imp["ok"] is False
    assert "not a directory" in d_imp["error"]

    # bay validate --json (local flag) emits valid JSON without Rich preamble
    fleet_dir = tmp_path / "valfleet"
    (fleet_dir / "hosts").mkdir(parents=True)
    (fleet_dir / "hosts" / "production").write_text("[production]\n192.0.2.10\n")
    (fleet_dir / "group_vars" / "all").mkdir(parents=True)
    (fleet_dir / "group_vars" / "all" / "main.yml").write_text("stack_name: teststack\n")
    r_val = runner.invoke(app, ["--fleet", str(fleet_dir), "validate", "--json"])
    doc = json.loads(r_val.stdout)
    assert doc["ok"] is False
    assert doc["command"] == "validate"
    assert "passed" in doc["data"]
    assert doc["data"]["failed"]


# ── 2. Cached JSON Schema validators ────────────────────────────────────────


def test_schema_loaders_and_validators_are_cached() -> None:
    bay_toml.load_schema_file.cache_clear()
    bay_toml.validator_for_schema.cache_clear()
    validate._load_schema.cache_clear()
    validate._services_validator.cache_clear()

    s1 = bay_toml.load_schema()
    s2 = bay_toml.load_schema()
    assert s1 is s2
    assert bay_toml.load_schema_file.cache_info().hits >= 1

    v1 = bay_toml.validator_for_schema(fleet.LOCK_SCHEMA_PATH)
    v2 = bay_toml.validator_for_schema(fleet.LOCK_SCHEMA_PATH)
    assert v1 is v2
    assert bay_toml.validator_for_schema.cache_info().hits >= 1

    # compat + lockfile + fleet all hit the cached validator
    lockfile.problems({"lock_version": 2, "name": "a", "repo": None, "commit": None, "envs": {}})
    lockfile.problems({"lock_version": 2, "name": "b", "repo": None, "commit": None, "envs": {}})
    assert bay_toml.validator_for_schema.cache_info().hits >= 3

    vs1 = validate._services_validator()
    vs2 = validate._services_validator()
    assert vs1 is vs2
    assert validate._services_validator.cache_info().hits >= 1


# ── 3. Atomic writes ────────────────────────────────────────────────────────


def test_atomic_write_text_writes_preserves_mode_and_cleans_up_on_error(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "file.json"
    atomic_write_text(target, '{"a": 1}\n')
    assert target.read_text() == '{"a": 1}\n'
    assert (target.stat().st_mode & 0o777) == 0o644
    # No leftover temp files
    assert [p.name for p in target.parent.iterdir()] == ["file.json"]

    # Explicit mode preserved on subsequent write with mode=None
    atomic_write_text(target, '{"a": 2}\n', mode=0o600)
    assert (target.stat().st_mode & 0o777) == 0o600
    atomic_write_text(target, '{"a": 3}\n')
    assert target.read_text() == '{"a": 3}\n'
    assert (target.stat().st_mode & 0o777) == 0o600

    # Failure cleans up temp file and leaves original untouched
    with patch("os.replace", side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            atomic_write_text(target, '{"a": 4}\n')
    assert target.read_text() == '{"a": 3}\n'
    assert [p.name for p in target.parent.iterdir()] == ["file.json"]


# ── 4. _mitogen_env active interpreter fallback ─────────────────────────────


def test_mitogen_env_finds_active_interpreter_when_bay_dir_has_no_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BAY_NO_MITOGEN", raising=False)
    fake_pkg = tmp_path / "site-packages" / "ansible_mitogen"
    strategy = fake_pkg / "plugins" / "strategy"
    strategy.mkdir(parents=True)
    bay_dir = tmp_path / "framework-without-venv"
    bay_dir.mkdir()

    fake_spec = SimpleNamespace(
        submodule_search_locations=[str(fake_pkg)],
        origin=str(fake_pkg / "__init__.py"),
    )
    with patch("importlib.util.find_spec", return_value=fake_spec):
        env = ansible._mitogen_env(bay_dir)
    assert env == {
        "ANSIBLE_STRATEGY_PLUGINS": str(strategy),
        "ANSIBLE_STRATEGY": "mitogen_linear",
    }

    monkeypatch.setenv("BAY_NO_MITOGEN", "1")
    assert ansible._mitogen_env(bay_dir) == {}


# ── 5. Parallel multi-env bay status ────────────────────────────────────────


def test_status_document_queries_multiple_envs_in_parallel_preserving_order(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    (fleet_dir / "hosts").mkdir(parents=True)
    for name in ("alpha", "beta", "gamma"):
        (fleet_dir / "hosts" / name).write_text(f"[{name}]\n192.0.2.1\n")
    cx = Context.for_fleet_root(fleet_dir)

    active = 0
    max_active = 0
    lock = threading.Lock()

    def fake_run(argv: list[str], extra_env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
        nonlocal active, max_active
        env_name = argv[argv.index("ansible") + 1]
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        payload = {
            "plays": [
                {
                    "tasks": [
                        {
                            "hosts": {
                                f"host-{env_name}": {
                                    "rc": 0,
                                    "stdout": json.dumps({"result": "ok", "containers": []}),
                                }
                            }
                        }
                    ]
                }
            ]
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

    doc = receipts.status_document(cx, remote=True, run=fake_run)
    assert [b["env"] for b in doc["boxes"]] == ["alpha", "beta", "gamma"]
    assert max_active >= 2


# ── 6. Consolidated fleetsync.state() & cross-platform dead-claim detection ─


def test_fleetsync_state_porcelain_v2_edge_cases(tmp_path: Path) -> None:
    def _git(repo: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
            env={
                **os.environ,
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.invalid",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.invalid",
            },
        )
        return proc.stdout.strip()

    # Unborn repo
    unborn = tmp_path / "unborn"
    unborn.mkdir()
    _git(unborn, "init", "-q")
    assert fleetsync.state(unborn, fetch=False).is_git is False

    # Repo with remote + subdirectory + detached HEAD
    bare = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "-q", str(bare))
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(bare), str(work))
    sub = work / "subfleet"
    sub.mkdir()
    (sub / "bay.fleet.toml").write_text('name = "sub"\n')
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "init")
    _git(work, "push", "-q", "-u", "origin", "HEAD")

    st_sub = fleetsync.state(sub, fetch=True)
    assert st_sub.is_git is True
    assert st_sub.not_toplevel is True
    assert st_sub.in_sync is True
    assert st_sub.dirty_paths == []

    # Dirty file in subdirectory strips prefix cleanly
    (sub / "extra.txt").write_text("hi\n")
    st_dirty = fleetsync.state(sub, fetch=False)
    assert st_dirty.dirty_paths == ["extra.txt"]

    # Detached HEAD reports branch=None
    sha = _git(work, "rev-parse", "HEAD")
    _git(work, "checkout", "-q", "--detach", sha)
    st_det = fleetsync.state(work, fetch=False)
    assert st_det.branch is None
    assert st_det.upstream is None


def test_cross_platform_dead_claim_detection_on_non_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr("platform.node", lambda: "macbook-pro")
    monkeypatch.setattr(fleetsync, "hostname", lambda: "macbook-pro")

    # Pretend /etc/machine-id does not exist (as on macOS)
    orig_read_bytes = Path.read_bytes

    def no_machine_id(self: Path) -> bytes:
        if str(self) == "/etc/machine-id":
            raise FileNotFoundError(str(self))
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", no_machine_id)
    monkeypatch.setattr(os, "readlink", lambda _p: (_ for _ in ()).throw(FileNotFoundError()))

    # Mock ps -p <pid> -o lstart=
    lstarts = {os.getpid(): "Mon Dec  6 10:00:00 2026", 424242: "Mon Dec  6 09:00:00 2026"}
    alive = {os.getpid(), 424242}

    def fake_kill(pid: int, sig: int) -> None:
        if pid not in alive:
            raise ProcessLookupError(3, "No such process")

    def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        pid = int(cmd[cmd.index("-p") + 1])
        if pid in lstarts:
            return subprocess.CompletedProcess(cmd, 0, lstarts[pid] + "\n", "")
        return subprocess.CompletedProcess(cmd, 1, "", "")

    monkeypatch.setattr(os, "kill", fake_kill)
    monkeypatch.setattr(subprocess, "run", fake_run)

    mine = fleetsync.run_id()
    assert mine != ""
    assert len(mine.split(":")) == 4

    # Own claim -> own
    assert fleetsync.claim_state({"claimed_by": "macbook-pro", "claimed_run": mine}) == fleetsync.CLAIM_OWN

    # Live other process -> live
    other_run = fleetsync.run_id(424242)
    assert fleetsync.claim_state({"claimed_by": "macbook-pro", "claimed_run": other_run}) == fleetsync.CLAIM_LIVE

    # Process dies -> dead (not stuck for 30 min!)
    alive.remove(424242)
    del lstarts[424242]
    assert fleetsync.claim_state({"claimed_by": "macbook-pro", "claimed_run": other_run}) == fleetsync.CLAIM_DEAD

    # Reused PID with new lstart -> dead
    alive.add(424242)
    lstarts[424242] = "Mon Dec  6 11:30:00 2026"
    assert fleetsync.claim_state({"claimed_by": "macbook-pro", "claimed_run": other_run}) == fleetsync.CLAIM_DEAD


# ── 7. Per-box env_busy claim scoping ───────────────────────────────────────


def test_per_box_env_busy_allows_disjoint_boxes_and_blocks_overlap(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    (fleet_dir / "projects" / "app1").mkdir(parents=True)
    (fleet_dir / "bay.fleet.toml").write_text(
        'name = "fleet"\nformat = 2\ndefault_box = "box-1"\ndefault_domain = "example.invalid"\n\n'
        '[boxes.box-1]\nenv = "production"\ngroup = "g1"\n\n'
        '[boxes.box-2]\nenv = "production"\ngroup = "g2"\n'
    )
    cx = Context.for_fleet_root(fleet_dir)
    lock_path = lockfile.lock_path(fleet_dir, "app1")
    now = fleetsync.now_iso()

    # Scoped pending claim on box-1 ONLY
    lockfile.write(
        lock_path,
        {
            "lock_version": 2,
            "name": "app1",
            "repo": None,
            "commit": "a" * 40,
            "envs": {
                "production": {
                    "box": "box-1",
                    "commit": "a" * 40,
                    "result": "pending",
                    "half_boxes": ["box-1"],
                    "claimed_by": "other-machine",
                    "claimed_at": now,
                    "claimed_run": "deadbeef1234:1:9999:12345",
                    "plan_id": "1" * 12,
                }
            },
        },
    )

    # Disjoint box-2 proceeds!
    assert planmod.foreign_claim(cx, {"production"}, "2" * 12, scoped_boxes={"box-2"}) is None
    # Overlapping box-1 blocks!
    holder = planmod.foreign_claim(cx, {"production"}, "2" * 12, scoped_boxes={"box-1"})
    assert holder is not None and holder["project"] == "app1"
    # Whole-env (scoped_boxes=None) blocks!
    assert planmod.foreign_claim(cx, {"production"}, "2" * 12) is not None

    # Whole-env claim (no half_boxes) blocks even a scoped box-2 run!
    raw = lockfile.read(lock_path)
    assert raw is not None
    raw["envs"]["production"].pop("half_boxes")
    lockfile.write(lock_path, raw)
    assert planmod.foreign_claim(cx, {"production"}, "2" * 12, scoped_boxes={"box-2"}) is not None


# ── 8. Git-synced bay vault edit / set ──────────────────────────────────────


def test_vault_set_refuses_diverged_and_commits_with_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bay_cli import runner as bay_runner

    def _git(repo: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
            env={
                **os.environ,
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.invalid",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.invalid",
            },
        )
        return proc.stdout.strip()

    bare = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "-q", str(bare))
    fleet_dir = tmp_path / "fleet"
    _git(tmp_path, "clone", "-q", str(bare), str(fleet_dir))
    (fleet_dir / "group_vars" / "production").mkdir(parents=True)
    secrets_file = fleet_dir / "group_vars" / "production" / "secrets.yml"
    secrets_file.write_text("ENCRYPTED-V1\n")
    (fleet_dir / ".vault_pass").write_text("dummy\n")
    _git(fleet_dir, "add", ".")
    _git(fleet_dir, "commit", "-q", "-m", "init")
    _git(fleet_dir, "push", "-q", "-u", "origin", "HEAD")

    def fake_run(cmd: list[str], **kw: Any) -> None:
        if "--output" in cmd:
            out = Path(cmd[cmd.index("--output") + 1])
            action = cmd[cmd.index("ansible-vault") + 1]
            out.write_text("secrets: {}\n" if action == "decrypt" else "ENCRYPTED-V2\n")

    monkeypatch.setattr(bay_runner, "run", fake_run)

    cx = Context.resolve(fleet_dir)
    try:
        # --commit --no-push commits updated vault file
        vault.set_key(typer_ctx(cx), "production", "API_KEY", "val1", commit=True, no_push=True)
        assert "bay: update production vault" in _git(fleet_dir, "log", "-1", "--pretty=%s")

        # Diverged fleet is refused
        other = tmp_path / "other"
        _git(tmp_path, "clone", "-q", str(bare), str(other))
        (other / "note.txt").write_text("other\n")
        _git(other, "add", ".")
        _git(other, "commit", "-q", "-m", "other commit")
        _git(other, "push", "-q")

        with pytest.raises(fleetsync.SyncError) as err:
            vault.set_key(typer_ctx(cx), "production", "API_KEY", "val2")
        assert err.value.reason == fleetsync.REASON_DIVERGED
    finally:
        ansible.bind_fleet(None)


# ── 9. Double-compilation & duplicate host_map elimination + M123/01 ────────


def test_up_compiles_once_and_reuses_host_map(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_plan_up import FakeBox, commit_all, do_up, edit_app, git, make, world

    # Use a 2-box fleet so scope.compute reads host_map
    fleet_dir = tmp_path / "fleet"
    app_dir = tmp_path / "app"
    bare_app = tmp_path / "app.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare_app)], check=True)
    subprocess.run(["git", "clone", "-q", str(bare_app), str(app_dir)], check=True)
    (app_dir / "bay.toml").write_text(
        'name = "webapp"\nfleet = "myfleet"\nimage = "nginx:1.27"\nport = 80\nhealth = "none"\n\n'
        '[access]\nmode = "public"\n\n'
        '[deploy.production]\nbox = "box-1"\n'
    )
    commit_all(app_dir, "init app")
    git(app_dir, "push", "-q", "-u", "origin", "HEAD")

    fleet_dir.mkdir()
    git(fleet_dir, "init", "-q")
    (fleet_dir / "bay.fleet.toml").write_text(
        'name = "myfleet"\nformat = 2\ndefault_box = "box-1"\ndefault_domain = "example.invalid"\n\n'
        '[boxes.box-1]\nenv = "production"\ngroup = "g1"\n\n'
        '[boxes.box-2]\nenv = "production"\ngroup = "g2"\n'
    )
    (fleet_dir / "hosts").mkdir()
    (fleet_dir / "hosts" / "production").write_text("[g1]\n192.0.2.11\n[g2]\n192.0.2.12\n")
    (fleet_dir / "group_vars" / "production").mkdir(parents=True)
    (fleet_dir / "group_vars" / "all").mkdir(parents=True)
    (fleet_dir / "projects" / "webapp").mkdir(parents=True)
    lockfile.write(
        lockfile.lock_path(fleet_dir, "webapp"),
        {
            "lock_version": 2,
            "name": "webapp",
            "repo": str(bare_app),
            "commit": None,
            "toml_path": "bay.toml",
            "envs": {},
        },
    )
    commit_all(fleet_dir, "init fleet")

    compile_calls = 0
    real_compiled = planmod.compiled_fleet

    def counting_compiled(*args: Any, **kwargs: Any) -> Any:
        nonlocal compile_calls
        compile_calls += 1
        return real_compiled(*args, **kwargs)

    host_map_calls = 0

    def fake_host_map(cx: Context, box_env: str) -> tuple[dict[str, list[str]], None]:
        nonlocal host_map_calls
        host_map_calls += 1
        return {"192.0.2.11": ["box-1"], "192.0.2.12": ["box-2"]}, None

    fake_box = FakeBox()
    monkeypatch.setattr(planmod, "compiled_fleet", counting_compiled)
    monkeypatch.setattr(scopemod, "host_map", fake_host_map)
    monkeypatch.setattr(planmod, "default_receipt_reader", fake_box.read)
    monkeypatch.setattr(applymod, "default_deploy", fake_box.deploy)

    cx = Context.for_fleet_root(fleet_dir)
    proj = planmod.load_project(cx, "webapp", cwd=app_dir)
    res = applymod.up(proj, planmod.PlanOptions(env="production"), push=False)
    assert res["result"] == "ok"
    assert compile_calls == 1, f"expected 1 compile in bay up, got {compile_calls}"
    assert host_map_calls == 1, f"expected 1 host_map call in bay up, got {host_map_calls}"


def test_env_status_never_says_ok_when_running_lags_pinned() -> None:
    pin = "b" * 40
    old = "a" * 12
    rec = {"commit": pin, "result": "ok", "last_receipt_sha256": "r"}
    running = {"checked": True, "receipt_sha256": "r"}

    def older_order(target: str, run: str) -> str:
        return "older" if run == old else "same"

    word, why = applymod.env_status(
        rec, pin, pin, running, {"web": old}, track="branch", order=older_order
    )
    assert word == "building"
    assert "agree" not in why
    assert old in why

    word_pin, why_pin = applymod.env_status(
        rec, pin, pin, running, {"web": old}, track="pin", order=older_order
    )
    assert word_pin == "behind"
    assert "agree" not in why_pin

    # Frozen env in branch mode also reports behind, never ok
    word_frz, _ = applymod.env_status(
        {**rec, "frozen": True}, pin, pin, running, {"web": old}, track="branch", order=older_order
    )
    assert word_frz == "behind"


def test_no_input_change_suppresses_phantom_plan_step(tmp_path: Path) -> None:
    from test_plan_up import commit_all, git

    app_dir = tmp_path / "mono"
    bare_app = tmp_path / "mono.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare_app)], check=True)
    subprocess.run(["git", "clone", "-q", str(bare_app), str(app_dir)], check=True)
    (app_dir / "apps" / "web").mkdir(parents=True)
    (app_dir / "apps" / "admin").mkdir(parents=True)
    (app_dir / "apps" / "web" / "index.py").write_text("print('v1')\n")
    (app_dir / "apps" / "admin" / "index.py").write_text("print('a1')\n")
    (app_dir / "bay.toml").write_text(
        'name = "web"\nfleet = "f"\nport = 8000\n\n'
        '[build]\ndockerfile = "apps/web/Dockerfile"\nwatch = ["apps/web/**"]\n\n'
        '[deploy.production]\nbox = "box1"\n'
    )
    c1 = commit_all(app_dir, "c1")
    (app_dir / "apps" / "admin" / "index.py").write_text("print('a2')\n")
    c2 = commit_all(app_dir, "c2 admin only")
    git(app_dir, "push", "-q", "-u", "origin", "HEAD")

    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir()
    git(fleet_dir, "init", "-q")
    (fleet_dir / "bay.fleet.toml").write_text(
        'name = "f"\nformat = 2\ndefault_box = "box1"\ndefault_domain = "example.invalid"\n\n'
        '[boxes.box1]\nenv = "production"\n'
    )
    (fleet_dir / "projects" / "web").mkdir(parents=True)
    lockfile.write(
        lockfile.lock_path(fleet_dir, "web"),
        {
            "lock_version": 2,
            "name": "web",
            "repo": str(bare_app),
            "commit": c1,
            "toml_path": "bay.toml",
            "envs": {"production": {"box": "box1", "commit": c1, "result": "ok"}},
        },
    )
    commit_all(fleet_dir, "init fleet")

    cx = Context.for_fleet_root(fleet_dir)
    proj = planmod.load_project(cx, "web", cwd=app_dir)
    compiled_data = {
        "services": {
            "web": {
                "build": {
                    "dockerfile": "apps/web/Dockerfile",
                    "paths": {"include": ["apps/web/**"]},
                }
            }
        }
    }
    unchanged = planmod.no_input_change_containers(
        proj, compiled_data, proj.lock, c2, {"web": c1[:12]}
    )
    assert unchanged == {"web"}

    # code_status suppresses the phantom image/update step
    cs = planmod.code_status(
        {"web": c1[:12]},
        project="web",
        track="branch",
        in_fleet=False,
        pinned_commit=c1,
        wanted_commit=c2,
        order=planmod._code_orderer(proj),
        no_input_change=unchanged,
    )
    assert cs.steps == []
    assert any("no build input changed" in line for line in cs.info)

    # Now touch apps/web/index.py -> input DID change -> step IS emitted
    (app_dir / "apps" / "web" / "index.py").write_text("print('v2')\n")
    c3 = commit_all(app_dir, "c3 web change")
    unchanged3 = planmod.no_input_change_containers(
        proj, compiled_data, proj.lock, c3, {"web": c1[:12]}
    )
    assert unchanged3 == set()
    cs3 = planmod.code_status(
        {"web": c1[:12]},
        project="web",
        track="branch",
        in_fleet=False,
        pinned_commit=c1,
        wanted_commit=c3,
        order=planmod._code_orderer(proj),
        no_input_change=unchanged3,
    )
    assert len(cs3.steps) == 1 and cs3.steps[0]["kind"] == "image"
