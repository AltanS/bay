"""The log archive survives a container recreate (M123 / 02).

`logs = "<d>"` turns on the host archiver, which copies the Docker logs of a
container once a minute. A recreate removes the container, and with it every
line written since the last run. Each path that removes an archived container
therefore runs the archiver once first, after the stop and before the remove:

- the reconciler (`test_flush_before_remove_reconciler*`),
- rebuild.sh, local build path and pull path (`test_flush_before_remove_rebuild*`),
- the Ansible deploy (`test_flush_before_remove_ansible*`).

`logs_max_size` and the always-compiled cap are `test_logs_max_size*`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import yaml
from jinja2 import Environment

from bay_cli import bay_toml
from bay_reconcile import ContainerState, Plan, ReconcilerConfig, Recreate, Remove, execute, logflush
from bay_reconcile.bundle import load_bundle
from bay_reconcile.models import CanarySwap
from bay_reconcile.sdk_client import SdkDockerClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_compile import FIXTURE, SHOP, compiled, edit  # noqa: E402
from test_rebuild_config import _render_rebuild_sh  # noqa: E402
from test_reconcile_bundle_config_render import _render  # noqa: E402
from test_reconcile_execute import FakeDockerClient, _spec  # noqa: E402

LOG_ROLE = ROOT / "roles" / "log_archive"
DEPLOY_STACK = ROOT / "roles" / "deploy_stack" / "tasks"


# ── reconciler ───────────────────────────────────────────────────────────────


class FlushingClient(FakeDockerClient):
    """A FakeDockerClient that records the archiver call in the same call list."""

    def __init__(self, *args: Any, fail: bool = False, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self.fail = fail

    def flush_logs(
        self, unit: str, *, timeout: float, systemctl: str = "/usr/bin/systemctl"
    ) -> None:
        name = unit.split("@", 1)[1].removesuffix(".service")
        with self._lock:
            self.calls.append(("flush", name))
            self.units = [*getattr(self, "units", []), (unit, timeout)]
            self.systemctls = [*getattr(self, "systemctls", []), systemctl]
        if self.fail:
            raise RuntimeError("exit 1: sudo: a password is required")


def _ops(client: FakeDockerClient, name: str = "web") -> list[str]:
    return [str(c[0]) for c in client.calls if len(c) > 1 and c[1] == name]


def _state(name: str) -> dict[str, ContainerState]:
    return {name: ContainerState(name, exists=True, config_hash="old")}


def test_flush_before_remove_reconciler_recreate() -> None:
    client = FlushingClient(_state("web"))
    cfg = ReconcilerConfig(log_flush=frozenset({"web"}))
    report = execute(Plan((Recreate(_spec("web", config_hash="new"), "changed"),)), client, config=cfg)
    assert report.ok
    ops = _ops(client)
    assert ops.index("stop") < ops.index("flush") < ops.index("rename") < ops.index("create")
    assert ("remove", "web-bay-rollback") in client.calls
    assert client.calls.index(("flush", "web")) < client.calls.index(("remove", "web-bay-rollback"))


def test_flush_before_remove_reconciler_orphan_remove() -> None:
    client = FlushingClient(_state("old"))
    cfg = ReconcilerConfig(log_flush=frozenset({"old"}))
    execute(Plan((Remove("old", "orphan"),)), client, config=cfg)
    ops = _ops(client, "old")
    assert ops.index("stop") < ops.index("flush") < ops.index("remove")


def test_flush_before_remove_reconciler_canary_swap() -> None:
    client = FlushingClient(_state("web"))
    cfg = ReconcilerConfig(log_flush=frozenset({"web"}), healthcheck_poll=0.001)
    report = execute(
        Plan((CanarySwap(_spec("web", config_hash="new", zero_downtime=True), "changed"),)),
        client,
        config=cfg,
    )
    assert report.ok
    # The old container is flushed, not the canary, and before its remove.
    assert [c for c in client.calls if c[0] == "flush"] == [("flush", "web")]
    calls = client.calls
    assert calls.index(("flush", "web")) < calls.index(("remove", "web"))


def test_flush_before_remove_reconciler_only_archived_containers() -> None:
    client = FlushingClient(_state("web"))
    cfg = ReconcilerConfig(log_flush=frozenset({"other"}))
    execute(Plan((Recreate(_spec("web", config_hash="new"), "changed"),)), client, config=cfg)
    assert "flush" not in _ops(client)


def test_flush_before_remove_reconciler_never_fails_the_deploy(
    capsys: pytest.CaptureFixture[str],
) -> None:
    client = FlushingClient(_state("web"), fail=True)
    cfg = ReconcilerConfig(log_flush=frozenset({"web"}))
    report = execute(Plan((Recreate(_spec("web", config_hash="new"), "changed"),)), client, config=cfg)
    assert report.ok, "a failed flush must not fail the recreate"
    assert _ops(client) == ["stop", "flush", "rename", "create"]
    assert ("remove", "web-bay-rollback") in client.calls
    err = capsys.readouterr().err
    assert err.count("log flush for web failed") == 1
    assert "password is required" in err


def test_flush_before_remove_reconciler_bundle_carries_the_names() -> None:
    bundle = load_bundle({"containers": [], "config": {"log_flush": ["web", "db"]}})
    assert bundle.config.log_flush == frozenset({"web", "db"})
    assert load_bundle({"containers": []}).config.log_flush == frozenset()
    with pytest.raises(ValueError, match="log_flush"):
        load_bundle({"containers": [], "config": {"log_flush": "web"}})


# ── fake units: a systemctl and a sudo that act like the real two ───────────
# State lives in $FAKE: `unit_state`, `unit_mark` (the InactiveEnterTimestamp
# stand-in) and `unit_mode`, which says what `sudo ... start --no-block` does:
#   ok      the unit runs for 0.6 s, then goes inactive with a newer mark
#   queued  the job is accepted and never starts (waits behind docker.service)
#   stuck   the unit starts and never ends
#   hang    sudo never returns and ignores TERM (a root child the caller cannot kill)
#   denied  sudo refuses (no sudoers rule)

_FAKE_SYSTEMCTL = r"""#!/usr/bin/env bash
[[ "$1" == show ]] || { echo "fake systemctl: only show: $*" >&2; exit 2; }
echo "ActiveState=$(cat "${FAKE}/unit_state")"
echo "InactiveEnterTimestampMonotonic=$(cat "${FAKE}/unit_mark")"
"""

_FAKE_SUDO = r"""#!/usr/bin/env bash
echo "sudo $*" >>"${FAKE}/calls.log"
[[ "$1" == "-n" ]] || { echo "sudo: a password is required" >&2; exit 1; }
shift 2
[[ "$1" == start && "$2" == --no-block ]] || { echo "unexpected: $*" >&2; exit 2; }
case "$(cat "${FAKE}/unit_mode")" in
  ok)
    echo activating >"${FAKE}/unit_state"
    ( sleep 0.6; echo $(( $(cat "${FAKE}/unit_mark") + 1 )) >"${FAKE}/unit_mark"
      echo inactive >"${FAKE}/unit_state" ) >/dev/null 2>&1 &
    exit 0 ;;
  queued) exit 0 ;;
  stuck) echo activating >"${FAKE}/unit_state"; exit 0 ;;
  hang)
    trap '' TERM INT HUP
    echo $$ >"${FAKE}/hang.pid"
    while true; do sleep 1; done ;;
  denied) echo "sudo: a password is required" >&2; exit 1 ;;
esac
"""


class FakeUnits:
    """The fake systemctl and sudo, and the state dir they share."""

    def __init__(self, root: Path, mode: str = "ok") -> None:
        self.dir = root / "fake"
        self.bin = root / "bin"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.bin.mkdir(parents=True, exist_ok=True)
        self.systemctl = self.bin / "systemctl"
        self.systemctl.write_text(_FAKE_SYSTEMCTL)
        (self.bin / "sudo").write_text(_FAKE_SUDO)
        for f in (self.systemctl, self.bin / "sudo"):
            f.chmod(0o755)
        (self.dir / "unit_state").write_text("inactive")
        (self.dir / "unit_mark").write_text("0")
        self.set_mode(mode)

    def set_mode(self, mode: str) -> None:
        (self.dir / "unit_mode").write_text(mode)

    @property
    def env(self) -> dict[str, str]:
        return {"FAKE": str(self.dir), "PATH": f"{self.bin}:/usr/bin:/bin"}

    @property
    def calls(self) -> list[str]:
        log = self.dir / "calls.log"
        return log.read_text().splitlines() if log.exists() else []

    def hung_pid(self) -> int | None:
        pid = self.dir / "hang.pid"
        return int(pid.read_text()) if pid.exists() else None

    def cleanup(self) -> None:
        pid = self.hung_pid()
        if pid:
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                pass


@pytest.fixture
def units(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    fake = FakeUnits(tmp_path)
    monkeypatch.setenv("FAKE", str(fake.dir))
    monkeypatch.setattr(logflush, "SUDO", str(fake.bin / "sudo"))
    monkeypatch.setattr(logflush, "SYSTEMCTL", str(fake.systemctl))
    monkeypatch.setattr(logflush, "POLL_SECONDS", 0.05)
    yield fake
    fake.cleanup()


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


# ── the limit is real: bay_reconcile.logflush ───────────────────────────────


def test_flush_before_remove_reconciler_limit_ok_run_waits_for_the_unit(units: FakeUnits) -> None:
    started = time.monotonic()
    logflush.flush_unit("bay-logarchive@web.service", limit=10)
    assert 0.5 < time.monotonic() - started < 5, "returns when the unit has run, not at the limit"
    assert units.calls == [f"sudo -n {units.systemctl} start --no-block bay-logarchive@web.service"]


def test_flush_before_remove_reconciler_limit_waits_out_a_run_that_is_stopping(
    units: FakeUnits,
) -> None:
    """`deactivating` is a run in progress too: it started before our lines."""
    (units.dir / "unit_state").write_text("deactivating")

    def finish() -> None:
        time.sleep(0.8)
        (units.dir / "unit_mark").write_text("1")
        (units.dir / "unit_state").write_text("inactive")

    threading.Thread(target=finish, daemon=True).start()
    logflush.flush_unit("bay-logarchive@web.service", limit=10)
    assert len(units.calls) == 1 and (units.dir / "unit_mark").read_text().strip() == "2"


def test_flush_before_remove_reconciler_limit_uses_the_systemctl_path_it_is_given(
    units: FakeUnits, tmp_path: Path
) -> None:
    other = tmp_path / "other-systemctl"
    other.write_text(units.systemctl.read_text())
    other.chmod(0o755)
    assert logflush.SYSTEMCTL != str(other)
    logflush.flush_unit("bay-logarchive@web.service", limit=5, systemctl=str(other))
    assert units.calls == [f"sudo -n {other} start --no-block bay-logarchive@web.service"]


def test_flush_before_remove_reconciler_limit_waits_out_a_run_in_progress(units: FakeUnits) -> None:
    """A tick that began before the stop did not see the last lines: run again after it."""
    (units.dir / "unit_state").write_text("activating")

    def finish() -> None:
        time.sleep(0.8)
        (units.dir / "unit_mark").write_text("1")
        (units.dir / "unit_state").write_text("inactive")

    threading.Thread(target=finish, daemon=True).start()
    logflush.flush_unit("bay-logarchive@web.service", limit=10)
    assert len(units.calls) == 1, "one more run was requested after the running one ended"
    assert (units.dir / "unit_mark").read_text().strip() == "2"


@pytest.mark.parametrize("mode", ["queued", "stuck"])
def test_flush_before_remove_reconciler_limit_ends_a_job_that_never_finishes(
    units: FakeUnits, mode: str
) -> None:
    units.set_mode(mode)
    started = time.monotonic()
    with pytest.raises(logflush.FlushError, match="did not finish within 2s"):
        logflush.flush_unit("bay-logarchive@web.service", limit=2)
    assert 1.9 < time.monotonic() - started < 6


def test_flush_before_remove_reconciler_limit_ends_a_run_that_is_still_going(
    units: FakeUnits,
) -> None:
    (units.dir / "unit_state").write_text("activating")
    started = time.monotonic()
    with pytest.raises(logflush.FlushError, match="still going after 2s"):
        logflush.flush_unit("bay-logarchive@web.service", limit=2)
    assert time.monotonic() - started < 6
    assert units.calls == [], "no second start while the first run is going"


def test_flush_before_remove_reconciler_limit_abandons_a_child_that_does_not_die(
    units: FakeUnits, monkeypatch: pytest.MonkeyPatch
) -> None:
    """sudo never returns and ignores TERM; the app user cannot SIGKILL a root child."""
    units.set_mode("hang")
    monkeypatch.setattr(logflush, "START_CALL_LIMIT", 1.0)

    def eperm(self: subprocess.Popen[Any]) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(subprocess.Popen, "kill", eperm)
    started = time.monotonic()
    with pytest.raises(logflush.FlushError, match="did not return"):
        logflush.flush_unit("bay-logarchive@web.service", limit=30)
    assert time.monotonic() - started < 4, "it did not wait for the child"
    pid = units.hung_pid()
    assert pid is not None and _alive(pid), "the child is still there: it was abandoned, not waited for"


def test_flush_before_remove_reconciler_limit_reports_a_refused_sudo(units: FakeUnits) -> None:
    units.set_mode("denied")
    with pytest.raises(logflush.FlushError, match="password is required"):
        logflush.flush_unit("bay-logarchive@web.service", limit=5)


def test_flush_before_remove_reconciler_sdk_passes_unit_and_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, float, str]] = []
    monkeypatch.setattr(
        "bay_reconcile.sdk_client.flush_unit",
        lambda unit, *, limit, systemctl: seen.append((unit, limit, systemctl)),
    )
    SdkDockerClient.__new__(SdkDockerClient).flush_logs(
        "bay-logarchive@web.service", timeout=7.5, systemctl="/bin/systemctl"
    )
    assert seen == [("bay-logarchive@web.service", 7.5, "/bin/systemctl")]


def test_flush_before_remove_reconciler_executor_uses_the_configured_unit_and_limit() -> None:
    client = FlushingClient(_state("web"))
    cfg = ReconcilerConfig(
        log_flush=frozenset({"web"}),
        log_flush_unit="other-archive",
        log_flush_timeout=12.0,
        log_flush_systemctl="/bin/systemctl",
    )
    execute(Plan((Recreate(_spec("web", config_hash="new"), "changed"),)), client, config=cfg)
    assert client.units == [("other-archive@web.service", 12.0)]
    assert client.systemctls == ["/bin/systemctl"]


# ── the bundle: reconcile.yml renders the names, the unit and the limit ─────


def test_flush_before_remove_reconciler_bundle_expression_renders_the_flush_config() -> None:
    rendered = _render(
        {
            "_reconcile_log_flush": ["web", "db"],
            "log_archive_unit_name": "x-archive",
            "log_archive_flush_timeout": "12",
            "log_archive_systemctl_path": "/bin/systemctl",
        }
    )
    assert rendered["config"]["log_flush"] == ["web", "db"]
    config = load_bundle(rendered).config
    assert config.log_flush == frozenset({"web", "db"})
    assert (config.log_flush_unit, config.log_flush_timeout) == ("x-archive", 12.0)
    assert config.log_flush_systemctl == "/bin/systemctl"
    defaults = load_bundle(_render()).config
    assert (defaults.log_flush_unit, defaults.log_flush_timeout) == ("bay-logarchive", 30.0)
    assert defaults.log_flush_systemctl == "/usr/bin/systemctl"


def test_flush_before_remove_reconciler_bundle_refuses_a_bad_systemctl_path() -> None:
    with pytest.raises(ValueError, match="log_flush_systemctl"):
        load_bundle({"containers": [], "config": {"log_flush_systemctl": "systemctl; id"}})


def test_flush_before_remove_reconciler_bundle_refuses_a_bad_unit_name() -> None:
    with pytest.raises(ValueError, match="log_flush_unit"):
        load_bundle({"containers": [], "config": {"log_flush_unit": "a b; rm"}})


def test_flush_before_remove_reconciler_selects_archived_containers_with_real_ansible(
    tmp_path: Path,
) -> None:
    tasks = _tasks(ROOT / "roles" / "container_lifecycle" / "tasks" / "reconcile.yml")
    task = next(t for t in tasks if t.get("name") == "List the containers with a log archive")
    got = _run_ansible_facts(
        tmp_path,
        {"_reconcile_log_flush": task["ansible.builtin.set_fact"]["_reconcile_log_flush"]},
        {
            "active_services": {
                "web": {"log_retention": {"days": 3}},
                "plain": {"image": "x"},
                "odd": {"log_retention": "bad"},
            },
            "active_accessories": {"db": {"log_retention": {"days": 1}}},
        },
        ["_reconcile_log_flush"],
    )
    assert sorted(got["_reconcile_log_flush"]) == ["db", "web"]


# ── rebuild.sh ───────────────────────────────────────────────────────────────

_APP = {
    "build": {"repo": "https://github.com/acme/app.git", "branch": "main", "strategy": "remote"},
    "image": "zot.example.com/acme/app:latest",
    "access": "public",
    "domains": ["app.example.com"],
    "ports": {"internal": 8000},
    "log_retention": {"days": 14, "max_total_size": "1g"},
}
_PLAIN = {k: v for k, v in _APP.items() if k != "log_retention"}


def _helpers(script: str) -> str:
    """The flush helpers and their array, cut out of a rendered rebuild.sh."""
    start = script.index("LOG_ARCHIVE_SERVICES=(")
    marker = script.index("_log_boundary_marker() {")
    return script[start : script.index("\n}\n", marker) + 3]


# Fake docker for the bash tests: the first `inspect --format {{.Id}}` answers
# with the id of the old container, the next with the new one. With
# `no_container` an inspect finds nothing (a first deploy).
_FAKE_DOCKER_IDS = r"""#!/usr/bin/env bash
echo "docker $*" >>"${FAKE}/calls.log"
if [[ "$1" == inspect ]]; then
  [[ -f "${FAKE}/no_container" ]] && exit 1
  n=$(cat "${FAKE}/inspects" 2>/dev/null || echo 0)
  echo $((n + 1)) >"${FAKE}/inspects"
  if [[ "$n" == 0 ]]; then echo "aaaaaaaaaaaa1111111111"; else echo "bbbbbbbbbbbb2222222222"; fi
fi
exit 0
"""


def _run_bash(
    body: str,
    tmp_path: Path,
    *,
    mode: str = "ok",
    limit: int = 5,
    no_container: bool = False,
    timeout: int = 60,
) -> tuple[list[str], str, float]:
    """Run `body` against the fake units and docker; return (calls, output, seconds)."""
    fake = FakeUnits(tmp_path, mode)
    (fake.bin / "docker").write_text(_FAKE_DOCKER_IDS)
    (fake.bin / "docker").chmod(0o755)
    if no_container:
        (fake.dir / "no_container").write_text("1")
    script = tmp_path / "t.sh"
    script.write_text(
        "set -euo pipefail\n"
        f'STACK_DIR={tmp_path}/stack\nmkdir -p "$STACK_DIR/logs/services/app"\n'
        '_log() { echo "[rebuild] $*"; }\n'
        + body.replace("@@FAKE_SYSTEMCTL@@", str(fake.systemctl)).replace("@@LIMIT@@", str(limit))
    )
    started = time.monotonic()
    try:
        proc = subprocess.run(
            ["bash", str(script)], env=fake.env, capture_output=True, text=True,
            check=False, timeout=timeout,
        )
    finally:
        fake.cleanup()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return fake.calls, proc.stdout, time.monotonic() - started


_OVERRIDES = 'LOG_ARCHIVE_SYSTEMCTL="@@FAKE_SYSTEMCTL@@"\nLOG_FLUSH_LIMIT=@@LIMIT@@\n'


@pytest.fixture(scope="module")
def archived_script() -> str:
    return _render_rebuild_sh({"app": _APP}, ["app"], git_deploy_services=["app"])


def test_flush_before_remove_rebuild_local_path_order(archived_script: str) -> None:
    """Every stop of the service container is followed by the flush, then the rm."""
    stops = re.findall(
        r'^( *)docker stop "\$\{(\w+)\}" 2>/dev/null \|\| true\n'
        r'\1_flush_logs_before_rm "\$\{\2\}"\n'
        r'\1docker rm "\$\{\2\}" +2>/dev/null \|\| true\n',
        archived_script,
        re.MULTILINE,
    )
    # rollback x2 (a failed build and a failed rollback), pull path, local path
    assert len(stops) == 4, stops
    assert archived_script.count("docker stop \"${") == 4
    # The local path: flush, rm, then the container is started and the marker is written.
    local = archived_script[archived_script.index("# ── Restart with new image ──"):]
    assert (
        local.index("_flush_logs_before_rm")
        < local.index('docker rm "${SERVICE}"')
        < local.index('\n_log_boundary_marker "${SERVICE}"')
    )


def test_flush_before_remove_rebuild_pull_path_order(archived_script: str) -> None:
    pull = archived_script[archived_script.index("Restart container with the new image"):]
    assert (
        pull.index('docker stop "${SERVICE}"')
        < pull.index('_flush_logs_before_rm "${SERVICE}"')
        < pull.index('docker rm "${SERVICE}"')
        < pull.index('  _log_boundary_marker "${SERVICE}"')
    )


def test_flush_before_remove_rebuild_uses_the_unit_name_and_limit_of_the_role() -> None:
    script = _render_rebuild_sh(
        {"app": _APP}, ["app"], git_deploy_services=["app"],
        log_archive_unit_name="x-archive", log_archive_flush_timeout=12,
    )
    assert 'LOG_ARCHIVE_UNIT=x-archive\n' in script
    assert "LOG_FLUSH_LIMIT=12\n" in script
    default = _render_rebuild_sh({"app": _APP}, ["app"], git_deploy_services=["app"])
    assert "LOG_ARCHIVE_UNIT=bay-logarchive\n" in default and "LOG_FLUSH_LIMIT=30\n" in default


def test_flush_before_remove_rebuild_flushes_between_stop_and_rm(archived_script: str, tmp_path: Path) -> None:
    body = _helpers(archived_script) + _OVERRIDES + (
        'docker stop "app"\n_flush_logs_before_rm "app"\ndocker rm "app"\n'
    )
    calls, out, _ = _run_bash(body, tmp_path)
    sudo = next(i for i, c in enumerate(calls) if c.startswith("sudo -n "))
    assert calls.index("docker stop app") < sudo < calls.index("docker rm app")
    assert calls[sudo].endswith("start --no-block bay-logarchive@app.service")
    assert "log flush" not in out


@pytest.mark.parametrize("mode", ["queued", "stuck"])
def test_flush_before_remove_rebuild_limit_ends_a_job_that_never_finishes(
    archived_script: str, tmp_path: Path, mode: str
) -> None:
    body = _helpers(archived_script) + _OVERRIDES + '_flush_logs_before_rm "app"\necho after-flush\n'
    _, out, seconds = _run_bash(body, tmp_path, mode=mode, limit=2)
    assert out.count("log flush for app failed") == 1
    assert "did not finish within 2s" in out and "after-flush" in out
    assert 1.5 < seconds < 8


def test_flush_before_remove_rebuild_limit_abandons_a_child_that_does_not_die(
    archived_script: str, tmp_path: Path
) -> None:
    """sudo never returns and ignores TERM: the flush gives up after the 5 s call limit."""
    body = _helpers(archived_script) + _OVERRIDES + '_flush_logs_before_rm "app"\necho after-flush\n'
    fake_dir = tmp_path / "fake"
    _, out, seconds = _run_bash(body, tmp_path, mode="hang", limit=30)
    assert "log flush for app failed (the start call failed or did not return)" in out
    assert "after-flush" in out
    assert seconds < 12, "bash did not wait for the child"
    # _run_bash killed the abandoned child in its cleanup; it had written its pid.
    assert (fake_dir / "hang.pid").exists()


# sudo is setuid root: from the app user, `kill -0 <pid of sudo>` fails with EPERM
# while sudo is alive. The fake sudo here runs as the test user, where kill -0
# works, so this shadows `kill -0` to answer 1 as it does against a root child.
_KILL_EPERM = 'kill() { if [[ "${1:-}" == "-0" ]]; then return 1; fi; builtin kill "$@"; }\n'


def test_flush_before_remove_rebuild_limit_holds_when_kill_0_cannot_see_the_child(
    archived_script: str, tmp_path: Path
) -> None:
    """kill -0 reads as "exited" for a live root child: the flush must not `wait` on it."""
    body = (
        _KILL_EPERM
        + _helpers(archived_script)
        + _OVERRIDES
        + '_flush_logs_before_rm "app"\necho after-flush\n'
    )
    _, out, seconds = _run_bash(body, tmp_path, mode="hang", limit=30, timeout=25)
    assert "log flush for app failed (the start call failed or did not return)" in out
    assert "after-flush" in out
    assert seconds < 12, "the flush waited on a child that never returns"


def test_flush_before_remove_rebuild_a_late_child_leaves_no_file_behind(
    archived_script: str, tmp_path: Path
) -> None:
    tmp = tmp_path / "tmpdir"
    tmp.mkdir()
    body = (
        f"export TMPDIR={tmp}\n"
        + _helpers(archived_script)
        + _OVERRIDES
        + '_flush_logs_before_rm "app"\necho after-flush\n'
    )
    _run_bash(body, tmp_path, mode="ok")
    assert list(tmp.iterdir()) == []
    _run_bash(body, tmp_path / "again", mode="hang", limit=30, timeout=25)
    assert list(tmp.iterdir()) == []


def test_flush_before_remove_rebuild_waits_out_a_run_that_is_stopping(
    archived_script: str, tmp_path: Path
) -> None:
    body = (
        _helpers(archived_script)
        + _OVERRIDES
        + 'echo deactivating >"${FAKE}/unit_state"\n'
        + '( sleep 1; echo 5 >"${FAKE}/unit_mark"; echo inactive >"${FAKE}/unit_state" ) &\n'
        + '_flush_logs_before_rm "app"\necho after-flush\n'
    )
    calls, out, _ = _run_bash(body, tmp_path, mode="ok")
    assert "log flush for app failed" not in out
    # the request was made only after the stopping run ended
    assert len([c for c in calls if c.startswith("sudo")]) == 1


def test_flush_before_remove_rebuild_now_ms_falls_back_to_date_without_epochrealtime(
    archived_script: str, tmp_path: Path
) -> None:
    body = (
        _helpers(archived_script)
        + _OVERRIDES
        + "unset EPOCHREALTIME\n"
        + "a=$(_now_ms); sleep 1.1; b=$(_now_ms)\n"
        + '(( b - a >= 1000 )) && echo clock-moves || echo clock-stuck\n'
        + '[[ "${a}" =~ ^[0-9]{13}$ ]] && echo ms-13 || echo "bad-ms ${a}"\n'
    )
    _, out, _ = _run_bash(body, tmp_path)
    assert "clock-moves" in out and "ms-13" in out


def test_flush_before_remove_rebuild_refused_sudo_logs_one_line_and_goes_on(
    archived_script: str, tmp_path: Path
) -> None:
    body = _helpers(archived_script) + _OVERRIDES + '_flush_logs_before_rm "app"\necho after-flush\n'
    _, out, _ = _run_bash(body, tmp_path, mode="denied")
    assert out.count("log flush for app failed") == 1
    assert "after-flush" in out


def test_flush_before_remove_rebuild_skips_a_service_without_archive(tmp_path: Path) -> None:
    script = _render_rebuild_sh({"app": _PLAIN}, ["app"], git_deploy_services=["app"])
    body = _helpers(script) + _OVERRIDES + '_flush_logs_before_rm "app"\n_log_boundary_marker "app"\n'
    calls, _, _ = _run_bash(body, tmp_path)
    assert not any(c.startswith("sudo") for c in calls)
    assert not (tmp_path / "stack" / "logs" / "services" / "app" / "live.log").exists()


def test_flush_before_remove_rebuild_writes_the_boundary_marker(
    archived_script: str, tmp_path: Path
) -> None:
    body = _helpers(archived_script) + _OVERRIDES + '_flush_logs_before_rm "app"\n_log_boundary_marker "app"\n'
    _run_bash(body, tmp_path)
    live = (tmp_path / "stack" / "logs" / "services" / "app" / "live.log").read_text()
    assert re.fullmatch(
        r"--- bay: container app recreated at \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ, "
        r"old-id aaaaaaaaaaaa, new-id bbbbbbbbbbbb ---\n",
        live,
    ), live


def test_flush_before_remove_rebuild_first_deploy_writes_no_marker(
    archived_script: str, tmp_path: Path
) -> None:
    """No container before: nothing to segment from, as in the Ansible deploy."""
    body = _helpers(archived_script) + _OVERRIDES + '_flush_logs_before_rm "app"\n_log_boundary_marker "app"\n'
    _run_bash(body, tmp_path, no_container=True)
    assert not (tmp_path / "stack" / "logs" / "services" / "app" / "live.log").exists()


# The pull path, run for real against fakes (same harness idea as
# test_rebuild_pull_skip.py), with the fake sudo and systemctl above.

_OLD = "sha256:" + "1" * 64
_NEW = "sha256:" + "2" * 64
_FAKE_DOCKER = r"""#!/usr/bin/env bash
echo "docker $*" >>"${FAKE}/calls.log"
fmt=""
for ((i = 1; i <= $#; i++)); do
  [[ "${!i}" == "--format" || "${!i}" == "-f" ]] && { j=$((i + 1)); fmt="${!j}"; }
done
case "$1" in
  pull) exit 0 ;;
  inspect)
    [[ -f "${FAKE}/container" ]] || exit 1
    case "${fmt}" in
      "{{.Image}}") cat "${FAKE}/container" ;;
      "{{.State.Running}} {{.State.Restarting}}") cat "${FAKE}/state" ;;
      "{{.State.Running}} {{.State.Restarting}} {{.RestartCount}}") echo "$(cat "${FAKE}/state") 0" ;;
      "{{.State.Running}}") cut -d' ' -f1 "${FAKE}/state" ;;
      "{{.Id}}") cat "${FAKE}/container_id" ;;
      *"State.Health"*) echo none ;;
      *) echo "" ;;
    esac
    exit 0 ;;
  image)
    case "${fmt}" in "{{.Id}}") cat "${FAKE}/pulled" ;; *) echo "[]" ;; esac
    exit 0 ;;
  run | create)
    cp "${FAKE}/pulled" "${FAKE}/container"; echo "true false" >"${FAKE}/state"
    echo "newnewnewnew9999999999" >"${FAKE}/container_id"; exit 0 ;;
  *) exit 0 ;;
esac
"""


def test_flush_before_remove_rebuild_pull_path_real_run(tmp_path: Path) -> None:
    fake = FakeUnits(tmp_path)
    script = _render_rebuild_sh(
        {"app": _APP}, ["app"], log_archive_systemctl_path=str(fake.systemctl)
    )
    stack, bin_dir = tmp_path / "stack", fake.bin
    for d in (stack / "triggers", stack / "state", stack / "logs" / "services" / "app",
              tmp_path / "failed"):
        d.mkdir(parents=True, exist_ok=True)
    text = script.replace("/opt/teststack", str(stack))
    text = text.replace("/var/lib/bay/failed-commits", str(tmp_path / "failed"))
    text = text.replace("/etc/bay/alert.env", str(tmp_path / "no-alert.env"))
    (tmp_path / "rebuild.sh").write_text(text)
    fakes = {
        "docker": _FAKE_DOCKER,
        "curl": '#!/usr/bin/env bash\necho 200\n',
        "python3": "#!/usr/bin/env bash\nexit 0\n",
    }
    for name, body in fakes.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    (fake.dir / "pulled").write_text(_NEW)
    (fake.dir / "container").write_text(_OLD)
    (fake.dir / "container_id").write_text("oldoldoldold1111111111")
    (fake.dir / "state").write_text("true false")
    (stack / "state" / "app.json").write_text(
        '{"version":1,"consecutive_failures":0,"opened_at":null,'
        '"last_failure":null,"alerts":{"opened_sent":false,"last_blocked_alert_at":null}}\n')
    (stack / "triggers" / "app.trigger").write_text("corr-1\npull\nabc123def456\n")
    env = {**fake.env, "HOME": str(tmp_path),
           "TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "chat"}
    proc = subprocess.run(["bash", str(tmp_path / "rebuild.sh"), "app"], env=env,
                          capture_output=True, text=True, check=False, timeout=90)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    calls = fake.calls
    stop = calls.index("docker stop app")
    flush = next(i for i, c in enumerate(calls) if c.startswith("sudo -n "))
    rm = calls.index("docker rm app")
    assert stop < flush < rm
    assert calls[flush].endswith("start --no-block bay-logarchive@app.service")
    assert any(c.startswith("docker run") or c.startswith("docker create") for c in calls[rm:])
    live = (stack / "logs" / "services" / "app" / "live.log").read_text()
    assert re.search(
        r"--- bay: container app recreated at \S+, old-id oldoldoldold, new-id newnewnewnew ---", live
    ), live


# ── Ansible deploy ───────────────────────────────────────────────────────────


def _tasks(path: Path) -> list[dict[str, Any]]:
    return yaml.safe_load(path.read_text())


def test_flush_before_remove_ansible_boundary_task_runs_the_unit() -> None:
    tasks = _tasks(DEPLOY_STACK / "log_retention_boundary_pre.yml")
    names = [t["name"] for t in tasks]
    flush = tasks[names.index("Flush the log archive before containers are recreated")]
    capture = names.index("Capture pre-recreate container IDs")
    assert names.index(flush["name"]) > capture, "flush after the ids are read"
    argv = flush["ansible.builtin.command"]["argv"]
    assert argv[0] == "timeout" and argv[3:5] == ["systemctl", "start"]
    assert "bay-logarchive" in argv[5] and argv[5].endswith("@{{ item }}.service")
    assert flush["failed_when"] is False, "a failed flush never fails the deploy"
    assert flush["become"] is True and flush["become_user"] == "root"
    assert "Report a failed log flush" in names


def test_flush_before_remove_ansible_flush_precedes_the_container_pass() -> None:
    text = (DEPLOY_STACK / "main.yml").read_text()
    assert text.index("log_retention_boundary_pre.yml") < text.index("- name: Deploy containers")


def _render_sudoers(keys: list[str]) -> str:
    tasks = _tasks(LOG_ROLE / "tasks" / "main.yml")

    def walk(items: list[dict[str, Any]]) -> Any:
        for t in items:
            yield t
            yield from walk(t.get("block", []))

    task = next(t for t in walk(tasks) if str(t.get("name", "")).startswith("Let the app user start"))
    env = Environment(trim_blocks=True)
    env.tests["match"] = lambda value, pattern: re.match(pattern, value) is not None
    defaults = yaml.safe_load((LOG_ROLE / "defaults" / "main.yml").read_text())
    return env.from_string(task["ansible.builtin.copy"]["content"]).render(
        app_user="appuser",
        _log_archive_containers=[{"key": k, "value": {}} for k in keys],
        **defaults,
    )


def test_flush_before_remove_ansible_sudoers_allows_exactly_one_unit_per_service() -> None:
    body = _render_sudoers(["web", "api_v2", "x.y-z"])
    rules = [ln for ln in body.splitlines() if ln and not ln.startswith("#")]
    assert rules == [
        f"appuser ALL=(root) NOPASSWD: /usr/bin/systemctl start --no-block bay-logarchive@{k}.service"
        for k in ("web", "api_v2", "x.y-z")
    ]


def test_flush_before_remove_ansible_sudoers_drops_a_hostile_key() -> None:
    body = _render_sudoers(["web", "a b", "x,ALL", "y\\z", "ok"])
    rules = [ln for ln in body.splitlines() if ln and not ln.startswith("#")]
    assert [r.split("@")[1] for r in rules] == ["web.service", "ok.service"]


def test_flush_before_remove_ansible_sudoers_is_validated_before_install() -> None:
    tasks = _tasks(LOG_ROLE / "tasks" / "main.yml")

    def walk(items: list[dict[str, Any]]) -> Any:
        for t in items:
            yield t
            yield from walk(t.get("block", []))

    task = next(t for t in walk(tasks) if str(t.get("name", "")).startswith("Let the app user start"))
    copy = task["ansible.builtin.copy"]
    assert copy["validate"] == "visudo -cf %s" and copy["mode"] == "0440" and copy["owner"] == "root"


def test_flush_before_remove_ansible_timer_runs_once_a_minute() -> None:
    defaults = yaml.safe_load((LOG_ROLE / "defaults" / "main.yml").read_text())
    assert defaults["log_archive_timer_oncalendar"] == "*:*:00"
    timer = (LOG_ROLE / "templates" / "bay-logarchive@.timer.j2").read_text()
    assert "OnCalendar={{ log_archive_timer_oncalendar }}" in timer
    assert "AccuracySec=5s" in timer


# ── logs_max_size ────────────────────────────────────────────────────────────

_BASE: dict[str, Any] = {
    "name": "app",
    "fleet": "myfleet",
    "port": 3000,
    "access": {"mode": "public"},
    "deploy": {"production": {"domain": "app.example.com"}},
}


def test_logs_max_size_default_is_always_compiled(tmp_path: Path) -> None:
    fleet = tmp_path / "fleet"
    shutil.copytree(FIXTURE, fleet)
    out = yaml.safe_load(compiled(fleet).body())
    assert out["services"]["shop"]["log_retention"] == {"days": 7, "max_total_size": "1g"}
    assert "log_retention" not in out["services"]["gatus"]


def test_logs_max_size_overrides_the_default(tmp_path: Path) -> None:
    fleet = tmp_path / "fleet"
    shutil.copytree(FIXTURE, fleet)
    edit(fleet, SHOP, 'logs = "7d"', 'logs = "7d"\nlogs_max_size = "300m"')
    out = yaml.safe_load(compiled(fleet).body())
    assert out["services"]["shop"]["log_retention"] == {"days": 7, "max_total_size": "300m"}
    # Every archived container of the project gets the project's cap.
    for name, svc in out["services"].items():
        if name != "gatus" and "log_retention" in svc:
            assert svc["log_retention"]["max_total_size"] == "300m"


def test_logs_max_size_is_a_top_level_key() -> None:
    assert "logs_max_size" in bay_toml.TOP_LEVEL_KEYS


@pytest.mark.parametrize("value", ["1g", "500m", "2g", "512k"])
def test_logs_max_size_accepted_with_logs(value: str) -> None:
    assert bay_toml.validate({**_BASE, "logs": "14d", "logs_max_size": value}) == []


@pytest.mark.parametrize("where", ["service", "deploy"])
def test_logs_max_size_accepted_when_logs_is_set_elsewhere(where: str) -> None:
    doc: dict[str, Any] = {**_BASE, "logs_max_size": "1g"}
    if where == "service":
        doc["services"] = {"worker": {"logs": "7d"}}
    else:
        doc["deploy"] = {"production": {"domain": "app.example.com", "logs": "7d"}}
    assert bay_toml.validate(doc) == []


@pytest.mark.parametrize("extra", [{}, {"logs": "off"}])
def test_logs_max_size_refused_without_logs(extra: dict[str, Any]) -> None:
    violations = bay_toml.validate({**_BASE, **extra, "logs_max_size": "1g"}, fleet_defaults={})
    assert [v.path for v in violations] == ["logs_max_size"]
    assert "needs logs" in violations[0].message


def test_logs_max_size_accepted_when_only_the_fleet_default_sets_logs() -> None:
    """The compiler takes `logs` from the fleet defaults, so the validator must too."""
    doc = {**_BASE, "logs_max_size": "1g"}
    assert bay_toml.validate(doc, fleet_defaults={"logs": "7d"}) == []
    assert [v.path for v in bay_toml.validate(doc, fleet_defaults={"logs": "off"})] == ["logs_max_size"]


def test_logs_max_size_accepted_when_the_fleet_is_not_known() -> None:
    """`bay toml validate` on one file cannot see the fleet: no guess, no refusal."""
    assert bay_toml.validate({**_BASE, "logs_max_size": "1g"}) == []


def test_logs_max_size_fleet_default_logs_compiles_the_cap(tmp_path: Path) -> None:
    fleet = tmp_path / "fleet"
    shutil.copytree(FIXTURE, fleet)
    edit(fleet, SHOP, 'logs = "7d"\n', 'logs_max_size = "200m"\n')
    edit(fleet, Path("bay.fleet.toml"), 'logs = "off"', 'logs = "5d"')
    out = yaml.safe_load(compiled(fleet).body())
    assert out["services"]["shop"]["log_retention"] == {"days": 5, "max_total_size": "200m"}


@pytest.mark.parametrize("value", ["1G", "0m", "big", "1.5g", 5, "", "1g "])
def test_logs_max_size_refused_when_malformed(value: Any) -> None:
    violations = bay_toml.validate({**_BASE, "logs": "14d", "logs_max_size": value})
    assert [v.path for v in violations] == ["logs_max_size"], [str(v) for v in violations]


def test_logs_max_size_compiled_value_passes_the_deploy_validator_pattern() -> None:
    """validate.yml accepts `^[0-9]+[kKmMgG]?$`; every value bay.toml allows fits."""
    assert re.fullmatch(r"^[0-9]+[kKmMgG]?$", "1g")
    text = (DEPLOY_STACK / "validate.yml").read_text()
    assert "^[0-9]+[kKmMgG]?$" in text


# ── the id maps, built by the real ansible-core ─────────────────────────────
# Until this release both maps were built with `regex_replace(..., '\\1')`. On
# ansible-core 2.21 that returned the literal text `\1`, so every map was
# `{"\1": "\1"}`: the boundary marker task skipped every container and the flush
# below would have named a unit `bay-logarchive@\1`. Plain Jinja gives the right
# answer, which is why only a real run showed it.


def _run_ansible_facts(
    tmp_path: Path, facts: dict[str, Any], variables: dict[str, Any], names: list[str]
) -> dict[str, Any]:
    """Resolve `facts` (name -> template) with the real ansible-core and return `names`."""
    (tmp_path / "facts.yml").write_text(yaml.safe_dump(facts))
    out = tmp_path / "out.json"
    (tmp_path / "play.yml").write_text(
        yaml.safe_dump(
            [
                {
                    "hosts": "localhost",
                    "gather_facts": False,
                    "vars_files": ["facts.yml"],
                    "vars": variables,
                    "tasks": [
                        {
                            "ansible.builtin.copy": {
                                "dest": str(out),
                                "content": "{{ {"
                                + ", ".join(f"'{n}': {n}" for n in names)
                                + "} | to_json }}",
                            }
                        }
                    ],
                }
            ]
        )
    )
    env = {**os.environ, "ANSIBLE_LOCALHOST_WARNING": "False", "ANSIBLE_INVENTORY_UNPARSED_WARNING": "False"}
    proc = subprocess.run(
        [str(Path(sys.executable).parent / "ansible-playbook"), str(tmp_path / "play.yml")],
        cwd=tmp_path, env=env, capture_output=True, text=True, check=False, timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(out.read_text())


def test_flush_before_remove_ansible_id_maps_are_built_by_real_ansible(tmp_path: Path) -> None:
    maps: dict[str, Any] = {}
    for side in ("pre", "post"):
        for task in _tasks(DEPLOY_STACK / f"log_retention_boundary_{side}.yml"):
            facts = task.get("ansible.builtin.set_fact", {})
            if f"_log_retention_{side}_ids" in facts:
                maps[f"_log_retention_{side}_ids"] = facts[f"_log_retention_{side}_ids"]
    assert len(maps) == 2
    got = _run_ansible_facts(
        tmp_path,
        maps,
        {
            "_log_retention_boundary_containers": ["a-b", "web"],
            "_log_retention_pre_ids_raw": {
                "stdout_lines": ["/a-b abc123", "/web def456", "warning", "", "/x"]
            },
            "_log_retention_post_ids_raw": {"stdout_lines": ["/a-b zzz", "/web def456"]},
        },
        ["_log_retention_pre_ids", "_log_retention_post_ids"],
    )
    assert got == {
        "_log_retention_pre_ids": {"a-b": "abc123", "web": "def456"},
        "_log_retention_post_ids": {"a-b": "zzz", "web": "def456"},
    }


def test_logs_max_size_fleet_load_refuses_a_cap_without_logs_anywhere(tmp_path: Path) -> None:
    from bay_cli.fleet import FleetError, load_inputs

    fleet = tmp_path / "fleet"
    shutil.copytree(FIXTURE, fleet)
    edit(fleet, SHOP, 'logs = "7d"\n', 'logs_max_size = "200m"\n')  # defaults.logs is "off"
    with pytest.raises(FleetError, match="logs_max_size needs logs"):
        load_inputs(fleet, checkouts={"shop": fleet / "checkouts" / "shop"})


# ── plan and remove read the fleet [defaults] when they validate a bay.toml ─


def _wanted_doc(**top: Any) -> dict[str, Any]:
    doc = {
        "version": 3,
        "name": "app",
        "kind": "app",
        "deploy": {"production": {"box": "eu1"}},
        "services": {"web": {"image": "x:1"}},
    }
    doc.update(top)
    return doc


def _check(doc: dict[str, Any], fleet: dict[str, Any]) -> list[str]:
    import types

    from bay_cli import plan as planmod

    proj = types.SimpleNamespace(name="app", toml_path="projects/app/bay.toml")
    wanted = types.SimpleNamespace(doc=doc)
    blockers: list[str] = []
    planmod._check_wanted_doc(proj, wanted, "production", blockers, fleet)
    return [b for b in blockers if "logs_max_size" in b]


def test_logs_max_size_plan_refuses_a_cap_without_logs_anywhere() -> None:
    assert _check(_wanted_doc(logs_max_size="1g"), {"defaults": {}})


def test_logs_max_size_plan_accepts_a_cap_when_only_the_fleet_sets_logs() -> None:
    assert not _check(_wanted_doc(logs_max_size="1g"), {"defaults": {"logs": "14d"}})


def test_logs_max_size_remove_reads_the_fleet_defaults() -> None:
    text = (ROOT / "src" / "bay_cli" / "remove.py").read_text()
    assert "fleet_defaults=defaults" in text
