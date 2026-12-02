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
from pathlib import Path
from typing import Any

import pytest
import yaml
from jinja2 import Environment

from bay_cli import bay_toml
from bay_reconcile import ContainerState, Plan, ReconcilerConfig, Recreate, Remove, execute
from bay_reconcile.bundle import load_bundle
from bay_reconcile.models import CanarySwap
from bay_reconcile.sdk_client import SdkDockerClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_compile import FIXTURE, SHOP, compiled, edit  # noqa: E402
from test_rebuild_config import _render_rebuild_sh  # noqa: E402
from test_reconcile_execute import FakeDockerClient, _spec  # noqa: E402

LOG_ROLE = ROOT / "roles" / "log_archive"
DEPLOY_STACK = ROOT / "roles" / "deploy_stack" / "tasks"


# ── reconciler ───────────────────────────────────────────────────────────────


class FlushingClient(FakeDockerClient):
    """A FakeDockerClient that records the archiver call in the same call list."""

    def __init__(self, *args: Any, fail: bool = False, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self.fail = fail

    def flush_logs(self, name: str) -> None:
        with self._lock:
            self.calls.append(("flush", name))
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
    assert ops.index("stop") < ops.index("flush") < ops.index("remove") < ops.index("create")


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
    assert _ops(client) == ["stop", "flush", "remove", "create"]
    err = capsys.readouterr().err
    assert err.count("log flush for web failed") == 1
    assert "password is required" in err


def test_flush_before_remove_reconciler_bundle_carries_the_names() -> None:
    bundle = load_bundle({"containers": [], "config": {"log_flush": ["web", "db"]}})
    assert bundle.config.log_flush == frozenset({"web", "db"})
    assert load_bundle({"containers": []}).config.log_flush == frozenset()
    with pytest.raises(ValueError, match="log_flush"):
        load_bundle({"containers": [], "config": {"log_flush": "web"}})


def test_flush_before_remove_reconciler_sdk_starts_the_unit(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen.append((argv, kw))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("bay_reconcile.sdk_client.subprocess.run", fake_run)
    client = SdkDockerClient.__new__(SdkDockerClient)
    client.flush_logs("web")
    ((argv, kw),) = seen
    assert argv == ["sudo", "-n", "/usr/bin/systemctl", "start", "bay-logarchive@web.service"]
    assert kw["timeout"] <= 30 and not kw.get("shell")


def test_flush_before_remove_reconciler_sdk_reports_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, "", "sudo: a password is required\n")

    def timed_out(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(argv, 30)

    client = SdkDockerClient.__new__(SdkDockerClient)
    monkeypatch.setattr("bay_reconcile.sdk_client.subprocess.run", refused)
    with pytest.raises(RuntimeError, match="password is required"):
        client.flush_logs("web")
    monkeypatch.setattr("bay_reconcile.sdk_client.subprocess.run", timed_out)
    with pytest.raises(RuntimeError, match="timed out"):
        client.flush_logs("web")


def test_flush_before_remove_reconciler_bundle_expression_lists_archived_containers() -> None:
    """reconcile.yml names the archived containers in the bundle config."""
    text = (ROOT / "roles" / "container_lifecycle" / "tasks" / "reconcile.yml").read_text()
    assert "'log_flush': _reconcile_log_flush | default([])" in text
    assert "selectattr('value.log_retention', 'mapping')" in text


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
    end = script.index("# The marker the Ansible deploy writes")
    marker_end = script.index("\n}\n", script.index("_log_boundary_marker() {")) + 3
    del end
    return script[start:marker_end]


def _run_bash(body: str, tmp_path: Path, *, sudo_rc: int = 0) -> tuple[str, str]:
    """Run `body` with fake docker, sudo (and the real timeout); return (calls, output)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls.log"
    (bin_dir / "docker").write_text(f'#!/usr/bin/env bash\necho "docker $*" >>{calls}\nexit 0\n')
    (bin_dir / "sudo").write_text(f'#!/usr/bin/env bash\necho "sudo $*" >>{calls}\nexit {sudo_rc}\n')
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    script = tmp_path / "t.sh"
    script.write_text(
        "set -euo pipefail\n"
        f'STACK_DIR={tmp_path}/stack\nmkdir -p "$STACK_DIR/logs/services/app"\n'
        '_log() { echo "[rebuild] $*"; }\n' + body
    )
    proc = subprocess.run(
        ["bash", str(script)],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return (calls.read_text() if calls.exists() else ""), proc.stdout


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


def test_flush_before_remove_rebuild_flushes_between_stop_and_rm(
    archived_script: str, tmp_path: Path
) -> None:
    body = _helpers(archived_script) + (
        'docker stop "app"\n_flush_logs_before_rm "app"\ndocker rm "app"\n'
    )
    calls, _ = _run_bash(body, tmp_path)
    lines = calls.splitlines()
    assert lines.index("docker stop app") < lines.index(
        "sudo -n /usr/bin/systemctl start bay-logarchive@app.service"
    ) < lines.index("docker rm app")


def test_flush_before_remove_rebuild_failure_logs_one_line_and_goes_on(
    archived_script: str, tmp_path: Path
) -> None:
    body = _helpers(archived_script) + '_flush_logs_before_rm "app"\necho after-flush\n'
    calls, out = _run_bash(body, tmp_path, sudo_rc=1)
    assert out.count("log flush for app failed") == 1
    assert "after-flush" in out


def test_flush_before_remove_rebuild_skips_a_service_without_archive(tmp_path: Path) -> None:
    script = _render_rebuild_sh({"app": _PLAIN}, ["app"], git_deploy_services=["app"])
    body = _helpers(script) + '_flush_logs_before_rm "app"\n_log_boundary_marker "app"\n'
    calls, _ = _run_bash(body, tmp_path)
    assert "sudo" not in calls
    assert not (tmp_path / "stack" / "logs" / "services" / "app" / "live.log").exists()


def test_flush_before_remove_rebuild_writes_the_boundary_marker(
    archived_script: str, tmp_path: Path
) -> None:
    body = _helpers(archived_script) + '_flush_logs_before_rm "app"\n_log_boundary_marker "app"\n'
    _run_bash(body, tmp_path)
    live = (tmp_path / "stack" / "logs" / "services" / "app" / "live.log").read_text()
    assert re.fullmatch(
        r"--- bay: container app recreated at \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ, "
        r"old-id \S*, new-id \S* ---\n",
        live,
    ), live


# The pull path, run for real against fakes (same harness idea as
# test_rebuild_pull_skip.py, with a `sudo` fake that logs into the docker log).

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
      "{{.State.Running}}") cut -d' ' -f1 "${FAKE}/state" ;;
      "{{.Id}}") echo "abcdef0123456789" ;;
      *"State.Health"*) echo none ;;
      *) echo "" ;;
    esac
    exit 0 ;;
  image)
    case "${fmt}" in "{{.Id}}") cat "${FAKE}/pulled" ;; *) echo "[]" ;; esac
    exit 0 ;;
  run | create)
    cp "${FAKE}/pulled" "${FAKE}/container"; echo "true false" >"${FAKE}/state"; exit 0 ;;
  *) exit 0 ;;
esac
"""


def test_flush_before_remove_rebuild_pull_path_real_run(tmp_path: Path) -> None:
    script = _render_rebuild_sh({"app": _APP}, ["app"])
    stack, fake, bin_dir = tmp_path / "stack", tmp_path / "fake", tmp_path / "bin"
    for d in (stack / "triggers", stack / "state", stack / "logs" / "services" / "app",
              fake, bin_dir, tmp_path / "failed"):
        d.mkdir(parents=True, exist_ok=True)
    text = script.replace("/opt/teststack", str(stack))
    text = text.replace("/var/lib/bay/failed-commits", str(tmp_path / "failed"))
    text = text.replace("/etc/bay/alert.env", str(tmp_path / "no-alert.env"))
    (tmp_path / "rebuild.sh").write_text(text)
    fakes = {
        "docker": _FAKE_DOCKER,
        "sudo": '#!/usr/bin/env bash\necho "sudo $*" >>"${FAKE}/calls.log"\nexit 0\n',
        "curl": '#!/usr/bin/env bash\necho 200\n',
        "python3": "#!/usr/bin/env bash\nexit 0\n",
        "sleep": "#!/usr/bin/env bash\nexit 0\n",
    }
    for name, body in fakes.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    (fake / "pulled").write_text(_NEW)
    (fake / "container").write_text(_OLD)
    (fake / "state").write_text("true false")
    (stack / "state" / "app.json").write_text(
        '{"version":1,"consecutive_failures":0,"opened_at":null,'
        '"last_failure":null,"alerts":{"opened_sent":false,"last_blocked_alert_at":null}}\n')
    (stack / "triggers" / "app.trigger").write_text("corr-1\npull\nabc123def456\n")
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "FAKE": str(fake), "HOME": str(tmp_path),
           "TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "chat"}
    proc = subprocess.run(["bash", str(tmp_path / "rebuild.sh"), "app"], env=env,
                          capture_output=True, text=True, check=False, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    calls = (fake / "calls.log").read_text().splitlines()
    stop = calls.index("docker stop app")
    flush = calls.index("sudo -n /usr/bin/systemctl start bay-logarchive@app.service")
    rm = calls.index("docker rm app")
    assert stop < flush < rm
    assert any(c.startswith("docker run") or c.startswith("docker create") for c in calls[rm:])
    live = (stack / "logs" / "services" / "app" / "live.log").read_text()
    assert "--- bay: container app recreated at " in live
    assert "old-id abcdef012345, new-id abcdef012345 ---" in live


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
    assert argv[0] == "timeout" and argv[2:4] == ["systemctl", "start"]
    assert "bay-logarchive" in argv[4] and argv[4].endswith("@{{ item }}.service")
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
        f"appuser ALL=(root) NOPASSWD: /usr/bin/systemctl start bay-logarchive@{k}.service"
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
    violations = bay_toml.validate({**_BASE, **extra, "logs_max_size": "1g"})
    assert [v.path for v in violations] == ["logs_max_size"]
    assert "needs logs" in violations[0].message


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


def test_flush_before_remove_ansible_id_maps_are_built_by_real_ansible(tmp_path: Path) -> None:
    maps: dict[str, Any] = {}
    for side in ("pre", "post"):
        for task in _tasks(DEPLOY_STACK / f"log_retention_boundary_{side}.yml"):
            facts = task.get("ansible.builtin.set_fact", {})
            if f"_log_retention_{side}_ids" in facts:
                maps[f"_log_retention_{side}_ids"] = facts[f"_log_retention_{side}_ids"]
    assert len(maps) == 2
    (tmp_path / "maps.yml").write_text(yaml.safe_dump(maps))
    (tmp_path / "play.yml").write_text(
        yaml.safe_dump(
            [
                {
                    "hosts": "localhost",
                    "gather_facts": False,
                    "vars_files": ["maps.yml"],
                    "vars": {
                        "_log_retention_boundary_containers": ["a-b", "web"],
                        "_log_retention_pre_ids_raw": {
                            "stdout_lines": ["/a-b abc123", "/web def456", "warning", "", "/x"]
                        },
                        "_log_retention_post_ids_raw": {"stdout_lines": ["/a-b zzz", "/web def456"]},
                    },
                    "tasks": [
                        {
                            "ansible.builtin.copy": {
                                "dest": str(tmp_path / "out.json"),
                                "content": "{{ {'pre': _log_retention_pre_ids, "
                                "'post': _log_retention_post_ids} | to_json }}",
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
    got = json.loads((tmp_path / "out.json").read_text())
    assert got == {
        "pre": {"a-b": "abc123", "web": "def456"},
        "post": {"a-b": "zzz", "web": "def456"},
    }
