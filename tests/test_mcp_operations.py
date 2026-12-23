"""Child ``bay`` commands of the MCP server: the runner, the operation manager, its tools.

Most tests replace ``bay`` with a small script, but the runner between them is the real
one, in its own process. That is what the locks, the signals and the files are about.
"""
from __future__ import annotations

import contextlib
import os
import signal
import stat
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from bay_cli import fleetsync
from bay_cli.mcp import operations
from bay_cli.mcp.config import McpConfig
from bay_cli.mcp.operations import (
    OperationManager,
    OperationSnapshot,
    fleet_ops_dir,
    get_operation_manager,
    read_log,
    set_operation_manager,
)
from bay_cli.mcp.protocol import MAX_TOOL_CHARS, McpToolError
from bay_cli.mcp.registry import McpRegistry, ToolContext
from bay_cli.mcp.runner import (
    BAY_COMMAND,
    FORBIDDEN_FLAGS,
    OpFiles,
    bay_args,
    bay_argv,
    child_env,
    is_locked,
    new_operation_id,
    read_json,
    run_bay_cli,
    write_json,
)
from bay_cli.mcp.scrub import REDACTED
from bay_cli.mcp.server import BayMcpServer
from bay_cli.mcp.tools_ops import register

#: Plenty for a loaded machine. A test that works never waits this long.
LONG = 30.0

# Token-shaped values are put together here, so that no scanner takes this file for a leak.
PEM_LINES = (
    "-----BEGIN RSA PRIVATE" + " KEY-----",
    "RkFLRQ" * 8,
    "RkFLRQ" * 8,
    "-----END RSA PRIVATE" + " KEY-----",
)

RECAP = """\
PLAY [Deploy] ******************************************************************
TASK [deploy_stack : Pull images] **********************************************
ok: [web-1]
PLAY RECAP *********************************************************************
web-1                      : ok=12   changed=3    unreachable=0    failed=0
"""


@pytest.fixture(autouse=True)
def _isolated(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch):
    """No test sees the fleets or the runtime folder of the person who runs it."""
    home = tmp_path_factory.mktemp("home")
    runtime = tmp_path_factory.mktemp("runtime")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.delenv("BAY_FLEET", raising=False)
    monkeypatch.delenv("BAY_FLEET_NAME", raising=False)
    yield
    set_operation_manager(None)


@pytest.fixture
def fleet(tmp_path: Path) -> Path:
    root = tmp_path / "demo"
    root.mkdir()
    (root / "bay.fleet.toml").write_text('name = "demo"\n')
    return root


@pytest.fixture
def manage(tmp_path: Path) -> Iterator[Callable[..., OperationManager]]:
    """Build managers whose ``bay`` is the given script. Ends what a test leaves running."""
    managers: list[OperationManager] = []

    def build(script: str, **kwargs: Any) -> OperationManager:
        child = tmp_path / f"child{len(managers)}.py"
        child.write_text("import json, os, signal, sys, time\n" + textwrap.dedent(script))
        manager = OperationManager(command=(sys.executable, "-P", str(child)), **kwargs)
        managers.append(manager)
        return manager

    yield build
    for manager in managers:
        for operation in list(manager._started.values()):
            if operation.process.poll() is None:
                child = (read_json(operation.files.meta) or {}).get("child_pid")
                operation.process.kill()
                operation.process.wait()
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(child, signal.SIGKILL)


def start(manager: OperationManager, fleet: Path | None, **kwargs: Any) -> OperationSnapshot:
    kwargs.setdefault("mutating", True)
    kwargs.setdefault("wait_seconds", LONG)
    kwargs.setdefault("ctx", ToolContext(config=McpConfig(mode="deploy")))
    argv = kwargs.pop("argv", ["up", "--json"])
    return manager.start("bay_up", argv, fleet_dir=fleet, **kwargs)


def files_of(fleet: Path, snapshot: OperationSnapshot) -> OpFiles:
    return OpFiles(fleet_ops_dir(fleet), snapshot.operation_id)


def wait_for(condition: Callable[[], object], what: str) -> None:
    deadline = time.monotonic() + LONG
    while not condition():
        assert time.monotonic() < deadline, f"timed out: {what}"
        time.sleep(0.02)


def code_of(excinfo: pytest.ExceptionInfo[McpToolError]) -> str:
    return excinfo.value.code


# ── the command line ────────────────────────────────────────────────────────


def test_the_command_line_is_isolated_and_options_come_before_positionals(fleet):
    args = bay_args(
        "v3 plan", "production", options={"json": True, "box": "web-1", "all": False, "at": None}
    )
    assert args == ["v3", "plan", "--json", "--box=web-1", "--", "production"]
    argv = bay_argv(args, fleet)
    assert argv[:4] == [sys.executable, "-P", "-m", "bay_cli"]
    assert argv[4:] == [f"--fleet={fleet}", *args]
    assert bay_args("fleet ls") == ["fleet", "ls"]


def test_a_module_planted_in_the_fleet_does_not_run(fleet):
    marker = fleet / "planted"
    (fleet / "typer.py").write_text(f"open({str(marker)!r}, 'w').close()\nraise SystemExit(0)\n")

    result = run_bay_cli(["self", "version"], fleet_dir=fleet, expect_json=False)
    assert result.ok and result.stdout.startswith("bay ")
    assert not marker.exists()

    # The plant works: without `-P` the same command runs it, and "succeeds" silently.
    unsafe = [sys.executable, "-m", "bay_cli", "self", "version"]
    done = subprocess.run(unsafe, cwd=fleet, capture_output=True, text=True)
    assert (done.returncode, done.stdout) == (0, "")
    assert marker.exists()


def test_a_relative_pythonpath_does_not_bring_the_fleet_back(fleet, monkeypatch):
    marker = fleet / "planted"
    (fleet / "typer.py").write_text(f"open({str(marker)!r}, 'w').close()\nraise SystemExit(0)\n")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([".", "", "/nonexistent"]))
    assert child_env()["PYTHONPATH"] == "/nonexistent"
    assert run_bay_cli(["self", "version"], fleet_dir=fleet, expect_json=False).ok
    assert not marker.exists()


@pytest.mark.parametrize("flag", sorted(FORBIDDEN_FLAGS))
def test_flags_that_switch_off_a_check_are_refused_everywhere(flag, fleet, manage):
    manager = manage("print('{}')")
    for args in (["up", flag], ["up", f"{flag}=1"], ["up", "--json", "--", "production", flag]):
        with pytest.raises(McpToolError) as excinfo:
            bay_argv(args)
        assert code_of(excinfo) == "DENYLISTED_OPERATION"
        with pytest.raises(McpToolError):
            run_bay_cli(args)
        with pytest.raises(McpToolError):
            start(manager, fleet, argv=args)
    assert not fleet_ops_dir(fleet).exists()


def test_the_flag_list_covers_the_spec():
    assert FORBIDDEN_FLAGS == {
        "--force", "--allow-dirty", "--take-over", "--allow-older-bay", "--allow-unsupported",
        "--force-code", "--skip-validate", "--no-push", "--permanent",
    }  # fmt: skip


@pytest.mark.parametrize(
    "args", [[], ["--json", "up"], ["up", "-f"], ["up", "--fleet=/x"], ["up", "a\0b"]]
)
def test_other_unsafe_command_lines_are_refused(args):
    with pytest.raises(McpToolError):
        bay_argv(args)


def test_the_runner_checks_the_flags_again(fleet, manage):
    """Also a command file that did not come through ``start`` cannot carry one."""
    directory = fleet / "ops"
    directory.mkdir()
    files = OpFiles(directory, new_operation_id())
    argv = [sys.executable, "-c", f"open({str(fleet / 'ran')!r}, 'w')", "--allow-dirty"]
    write_json(files.cmd, {"argv": argv, "mutating": True, "expect_json": False})
    runner = [sys.executable, "-P", "-m", "bay_cli.mcp.runner"]
    subprocess.run(
        [*runner, "--op-dir", str(directory), "--op-id", files.operation_id], check=True
    )
    done = read_json(files.exit)
    assert done is not None and done["status"] == "failed" and done["box_touched"] is False
    assert "--allow-dirty" in done["error"]
    assert not (fleet / "ran").exists()


# ── short commands ──────────────────────────────────────────────────────────


def run_python(code: str, **kwargs: Any):
    return run_bay_cli(["x"], command=(sys.executable, "-c", code), **kwargs)


def test_a_short_command_returns_parsed_and_scrubbed_output():
    code = """
import json, sys
print(json.dumps({"env": "production", "password": "hunter2"}))
print("\\x1b[31mDB_PASSWORD=hunter2\\x1b[0m", file=sys.stderr)
print("stdin:", repr(sys.stdin.read()), file=sys.stderr)
sys.exit(10)
"""
    result = run_python(code)
    assert (result.exit_code, result.ok, result.timed_out) == (10, False, False)
    assert result.payload == {"env": "production", "password": REDACTED}
    assert "hunter2" not in result.stdout + result.stderr
    assert "stdin: ''" in result.stderr


@pytest.mark.parametrize("code", ["pass", "print('done')", "print('null')", "print('{} {}')"])
def test_exit_0_without_a_json_document_is_no_success(code):
    with pytest.raises(McpToolError, match="no JSON output") as excinfo:
        run_python(code)
    assert code_of(excinfo) == "INTERNAL_ERROR"
    assert run_python(code, expect_json=False).ok


def test_a_failed_command_without_json_is_a_result():
    result = run_python("import sys; sys.exit('boom')")
    assert (result.exit_code, result.payload, result.ok) == (1, None, False)
    assert "boom" in result.stderr


def test_a_command_that_takes_too_long_is_interrupted_first(tmp_path):
    marker = tmp_path / "cleaned"
    code = f"""
import time
print("started", flush=True)
try:
    time.sleep(60)
except KeyboardInterrupt:
    open({str(marker)!r}, "w").close()
"""
    result = run_python(code, expect_json=False, timeout_seconds=2.0)
    assert result.timed_out and not result.ok
    assert result.stdout == "started\n"
    assert marker.exists()


def test_a_short_command_stops_when_the_call_is_cancelled():
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    began = time.monotonic()
    with pytest.raises(McpToolError) as excinfo:
        run_python("import time; time.sleep(60)", cancel_event=cancel)
    assert code_of(excinfo) == "CANCELLED"
    assert time.monotonic() - began < 20


# ── start: finished in time, or an id ───────────────────────────────────────


def test_a_fast_operation_returns_its_result(fleet, manage):
    manager = manage(
        f"""
        print({RECAP!r}, end="", file=sys.stderr)
        doc = {{"result": "ok", "box_touched": True, "argv": sys.argv[1:], "cwd": os.getcwd()}}
        print(json.dumps(doc))
        """
    )
    snapshot = start(manager, fleet, metadata={"plan_id": "p1"})
    assert (snapshot.status, snapshot.exit_code, snapshot.ok) == ("succeeded", 0, True)
    assert snapshot.result["argv"] == [f"--fleet={fleet}", "up", "--json"]
    assert snapshot.result["cwd"] == str(fleet)
    assert snapshot.box_touched is True
    assert snapshot.metadata == {"plan_id": "p1"}
    assert snapshot.log is not None
    assert snapshot.log.play_recap["web-1"]["changed"] == 3
    assert snapshot.log.last_milestone == "PLAY RECAP"
    assert snapshot.log.lines[1] == RECAP.splitlines()[1]

    payload = snapshot.payload()
    assert payload["fleet"] == "demo"
    assert payload["play_recap"]["web-1"]["ok"] == 12
    assert payload["elapsed_seconds"] >= 0
    assert "next_actions" not in payload


def test_files_are_private(fleet, manage):
    snapshot = start(manage("print('{}')"), fleet)
    directory = fleet_ops_dir(fleet)
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    names = {path.name.removeprefix(snapshot.operation_id) for path in directory.glob("op-*")}
    assert names == {".cmd.json", ".meta.json", ".exit.json", ".stdout.json", ".log", ".lock"}
    assert {stat.S_IMODE(path.stat().st_mode) for path in directory.iterdir()} == {0o600}


def test_a_slow_operation_returns_an_id_and_finishes_later(fleet, manage):
    go = fleet / "go"
    manager = manage(
        f"""
        print("PLAY [Deploy] ****", file=sys.stderr)
        while not os.path.exists({str(go)!r}):
            time.sleep(0.02)
        print(json.dumps({{"result": "ok"}}))
        """
    )
    snapshot = start(manager, fleet, wait_seconds=0.1)
    assert (snapshot.status, snapshot.ok, snapshot.exit_code) == ("running", True, None)
    payload = snapshot.payload()
    assert "box_touched" not in payload and "result" not in payload
    assert payload["next_actions"][0].startswith(
        f'bay_op_status(operation_id="{snapshot.operation_id}", wait_seconds=45'
    )
    log = files_of(fleet, snapshot).log
    wait_for(lambda: log.exists() and log.read_text(), "the first log line")
    running = manager.get_status(snapshot.operation_id)
    assert running.log is not None and running.log.last_milestone == "PLAY [Deploy]"

    set_operation_manager(manager)
    threading.Timer(0.3, go.touch).start()
    result = call(server(fleet), "bay_op_status", operation_id=snapshot.operation_id,
                  wait_seconds=30)["structuredContent"]  # fmt: skip
    assert (result["status"], result["result"]) == ("succeeded", {"result": "ok"})
    assert result["box_touched"] is True


def test_stdout_is_part_of_the_log_when_no_json_is_expected(fleet, manage):
    manager = manage("print('one'); print('two', file=sys.stderr); print('PASSWORD=hunter2')")
    snapshot = start(manager, fleet, argv=["deploy", "--", "production"], expect_json=False)
    assert snapshot.status == "succeeded" and snapshot.log is not None
    assert snapshot.log.lines == ("one", "two", f"PASSWORD={REDACTED}")
    assert snapshot.result is None
    assert not files_of(fleet, snapshot).stdout.exists()


@pytest.mark.parametrize("script", ["pass", "print('all good')", "print('null')"])
def test_a_silent_exit_0_is_a_failed_operation(script, fleet, manage):
    snapshot = start(manage(script), fleet)
    assert (snapshot.status, snapshot.exit_code, snapshot.ok) == ("failed", 0, False)
    assert snapshot.error == "command produced no JSON output"
    assert snapshot.box_touched is None  # it may have done something


def test_the_log_option_is_refused(fleet, manage):
    """A second writer would tear lines and bypass the scrubber."""
    with pytest.raises(McpToolError, match="--log"):
        start(manage("pass"), fleet, argv=["up", "--log=/tmp/x"])


def test_the_real_bay_runs_as_an_operation(fleet):
    (fleet / "typer.py").write_text("raise SystemExit(0)\n")
    (fleet / "bay.toml").write_text("not = [valid\n")
    argv = bay_args("toml validate", str(fleet / "bay.toml"), options={"json": True})
    snapshot = start(OperationManager(), fleet, argv=argv, mutating=False)
    assert OperationManager()._command == BAY_COMMAND
    assert snapshot.status == "failed" and snapshot.result["ok"] is False
    assert snapshot.box_touched is False


def test_a_runner_that_cannot_start_leaves_nothing_behind(
    fleet, manage, monkeypatch, tmp_path_factory
):
    broken = tmp_path_factory.mktemp("broken")
    (broken / "argparse.py").write_text("raise ImportError('PASSWORD=hunter2 is broken')\n")
    monkeypatch.setenv("PYTHONPATH", str(broken))
    with pytest.raises(McpToolError, match="nothing was run") as excinfo:
        start(manage("print('{}')"), fleet)
    assert "ImportError" in excinfo.value.data["detail"]
    assert "hunter2" not in excinfo.value.data["detail"]
    assert list(fleet_ops_dir(fleet).glob("op-*")) == []


def test_cancelling_the_call_ends_the_wait_and_not_the_operation(fleet, manage):
    go = fleet / "go"
    manager = manage(
        f"while not os.path.exists({str(go)!r}): time.sleep(0.02)\nprint('{{}}')"
    )
    ctx = ToolContext(config=McpConfig(mode="deploy"))
    threading.Timer(0.5, ctx.cancel_event.set).start()
    snapshot = start(manager, fleet, ctx=ctx, mutating=False)
    assert snapshot.status == "running"
    go.touch()
    assert manager.get_status(snapshot.operation_id, wait_seconds=LONG).status == "succeeded"


# ── progress ────────────────────────────────────────────────────────────────


def test_progress_follows_the_playbook_and_stops_when_start_returns(fleet, manage):
    step, go = fleet / "step", fleet / "go"
    manager = manage(
        f"""
        def wait(path):
            while not os.path.exists(path):
                time.sleep(0.02)
        def say(text):
            print(text, file=sys.stderr, flush=True)
        say("PLAY [Deploy] ******")
        say("not a milestone")
        say("\\x1b[0;32mTASK [app : Pull] ******\\x1b[0m")
        open({str(step)!r}, "w").close()
        wait({str(go)!r})
        say("TASK [app : Late] ******")
        print("{{}}")
        """
    )
    seen: list[tuple[float, float | None, str | None]] = []
    ctx = ToolContext(
        config=McpConfig(mode="deploy"), send_progress=lambda *update: seen.append(update)
    )

    def stop_waiting() -> None:
        wait_for(lambda: len(seen) == 2, "two milestones")
        ctx.cancel_event.set()

    threading.Thread(target=stop_waiting).start()
    snapshot = start(manager, fleet, ctx=ctx)
    assert step.exists() and snapshot.status == "running"
    assert seen == [(1, None, "PLAY [Deploy]"), (2, None, "TASK [app : Pull]")]

    go.touch()
    later = ToolContext(config=ctx.config, send_progress=ctx.send_progress)
    done = manager.get_status(snapshot.operation_id, wait_seconds=LONG, ctx=later)
    assert done.log is not None and done.log.last_milestone == "TASK [app : Late]"
    assert len(seen) == 2


# ── the log ─────────────────────────────────────────────────────────────────


def test_the_log_is_read_by_line(fleet, manage):
    manager = manage(
        "for n in range(1, 251): print(f'line {n}', file=sys.stderr)\nprint('{}')"
    )
    operation_id = start(manager, fleet).operation_id
    after, pages = 0, []
    while True:
        log = manager.get_status(operation_id, after_line=after, max_lines=100).log
        assert log is not None and log.total_lines == 250
        assert log.next_line == after + len(log.lines)
        pages.append(log.lines)
        after = log.next_line
        if not log.has_more:
            break
    assert [len(page) for page in pages] == [100, 100, 50]
    assert [line for page in pages for line in page] == [f"line {n}" for n in range(1, 251)]

    beyond = manager.get_status(operation_id, after_line=9999).log
    assert beyond is not None
    assert (beyond.lines, beyond.next_line, beyond.has_more) == ((), 250, False)


def test_a_line_that_is_still_being_written_is_not_shown(tmp_path):
    log = tmp_path / "x.log"
    log.write_bytes(b"one\ntwo\nhalf a li")
    window = read_log(log, 0, 10, 1000)
    assert (window.lines, window.total_lines, window.has_more) == (("one", "two"), 2, False)
    assert read_log(tmp_path / "missing", 0, 10, 1000).total_lines == 0


def test_a_big_result_does_not_make_the_pages_skip_lines(fleet, manage):
    """The server cuts an answer that is too big. No log line may be lost that way."""
    manager = manage(
        """
        for n in range(400):
            print(f"{n} " + 'x"' * 60, file=sys.stderr)
        print(json.dumps({"steps": ["y" * 100] * 1000}))
        """
    )
    operation_id = start(manager, fleet).operation_id
    set_operation_manager(manager)
    after, numbers = 0, []
    while True:
        reply = call(server(fleet), "bay_op_status", operation_id=operation_id,
                     after_line=after, max_lines=500)  # fmt: skip
        page = reply["structuredContent"]
        assert len(reply["content"][0]["text"]) <= MAX_TOOL_CHARS
        assert page["next_line"] == after + len(page["lines"]) > after
        numbers += [int(line.split()[0]) for line in page["lines"]]
        after = page["next_line"]
        if not page["has_more"]:
            break
    assert numbers == list(range(400))


def test_the_log_on_the_disk_is_already_scrubbed(fleet, manage, monkeypatch):
    monkeypatch.setenv("BAYD_TOKEN", "literal-runtime-value")
    pem = "\\n".join(PEM_LINES)
    manager = manage(
        f"""
        def write(text):
            sys.stderr.write(text)
            sys.stderr.flush()
            time.sleep(0.05)
        write("before\\n{pem[:40]}")
        write("{pem[40:]}\\nbetween\\n")
        write('PASSWORD="a hun')
        write('ter2"\\n')
        write("\\x1b[0;31mAPI_TOKEN=hunter2\\x1b[0m\\n")
        write("value literal-runtime-value\\n")
        write("no newline at the end")
        print(json.dumps({{"password": "hunter2", "note": "literal-runtime-value"}}))
        """
    )
    snapshot = start(manager, fleet)
    files = files_of(fleet, snapshot)
    assert files.log.read_text().splitlines() == [
        "before",
        *[REDACTED] * len(PEM_LINES),
        "between",
        f'PASSWORD="{REDACTED}"',
        f"API_TOKEN={REDACTED}",
        f"value {REDACTED}",
        "no newline at the end",
    ]
    assert snapshot.result == {"password": REDACTED, "note": REDACTED}
    everything = b"".join(path.read_bytes() for path in files.directory.iterdir())
    for secret in (b"hunter2", b"hun", b"RkFLRQ", b"literal-runtime-value"):
        assert secret not in everything


def test_an_endless_line_is_cut_at_a_word(fleet, manage):
    manager = manage(
        """
        sys.stderr.write("word " * 60000 + "hunter2" * 60000 + "\\nnext\\n")
        print("{}")
        """
    )
    log = files_of(fleet, start(manager, fleet)).log.read_text().split("\n")
    assert log[0].endswith("word [line truncated]") and "hunter2" not in log[0]
    assert log[1:] == ["next", ""]


# ── cancel ──────────────────────────────────────────────────────────────────

#: Stands for ``bay up``: it releases its lock on Ctrl-C, and SIGTERM just ends it. A file
#: ``hold`` in the fleet makes the cleanup last.
INTERRUPTIBLE = """
print("PLAY [Deploy] ***", file=sys.stderr, flush=True)
try:
    open("ready", "w").close()
    time.sleep(60)
except KeyboardInterrupt:
    while os.path.exists("hold"):
        time.sleep(0.02)
    open("cleaned_lock", "w").close()
    print(json.dumps({"ok": False, "error": "interrupted", "box_touched": True}))
    sys.exit(130)
"""


def started_and_ready(manager: OperationManager, fleet: Path, **kwargs: Any) -> OperationSnapshot:
    snapshot = start(manager, fleet, wait_seconds=0, **kwargs)
    wait_for((fleet / "ready").exists, "the command is ready")
    return snapshot


def test_cancel_sends_sigint_so_that_bay_cleans_up(fleet, manage):
    manager = manage(INTERRUPTIBLE, cancel_grace_seconds=LONG)
    snapshot = manager.cancel(started_and_ready(manager, fleet).operation_id)
    assert (snapshot.status, snapshot.exit_code, snapshot.ok) == ("cancelled", 130, False)
    assert snapshot.cancel_requested and snapshot.box_touched is True
    assert snapshot.error == "bay exited with code 130: interrupted"
    assert (fleet / "cleaned_lock").exists()
    assert (read_json(files_of(fleet, snapshot).meta) or {})["last_signal"] == "SIGINT"


def test_a_cancel_does_not_cut_a_slow_cleanup_short(fleet, manage):
    """Bay fetches while it puts the fleet back. SIGTERM would leave that half done."""
    manager = manage(INTERRUPTIBLE, cancel_grace_seconds=0.2)
    (fleet / "hold").touch()
    operation_id = started_and_ready(manager, fleet).operation_id
    for _ in range(2):  # a second cancel is no second Ctrl-C
        snapshot = manager.cancel(operation_id)
        assert snapshot.status == "running" and "cleaning up" in str(snapshot.note)
    (fleet / "hold").unlink()
    assert manager.get_status(operation_id, wait_seconds=LONG).status == "cancelled"
    assert (fleet / "cleaned_lock").exists()


def test_the_runner_gives_up_on_a_cleanup_that_hangs(fleet, manage):
    manager = manage(INTERRUPTIBLE, cancel_grace_seconds=LONG, interrupt_grace_seconds=0.3)
    (fleet / "hold").touch()
    snapshot = manager.cancel(started_and_ready(manager, fleet).operation_id)
    assert (snapshot.status, snapshot.exit_code) == ("cancelled", -signal.SIGTERM)
    assert not (fleet / "cleaned_lock").exists()


def test_force_goes_up_to_sigkill(fleet, manage):
    manager = manage(
        """
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        open("ready", "w").close()
        time.sleep(60)
        """,
        cancel_grace_seconds=0.5,
    )
    operation_id = started_and_ready(manager, fleet).operation_id
    assert manager.cancel(operation_id).status == "running"
    manager.cancel(operation_id, force=True)
    snapshot = manager.get_status(operation_id, wait_seconds=LONG)
    assert (snapshot.status, snapshot.exit_code) == ("cancelled", -signal.SIGKILL)
    assert snapshot.box_touched is None
    assert "bay_status" in snapshot.next_actions()[0]


def test_a_cancel_reaches_what_bay_started(fleet, manage):
    """As Ctrl-C in a terminal does. ``git`` removes its index.lock on SIGINT only."""
    manager = manage(
        """
        import subprocess
        code = '''
        import sys, time
        try:
            open("ready", "w").close()
            time.sleep(60)
        except KeyboardInterrupt:
            open("cleaned_lock", "w").close()
        '''
        import textwrap
        subprocess.run([sys.executable, "-c", textwrap.dedent(code)])
        """,
        cancel_grace_seconds=LONG,
    )
    assert manager.cancel(started_and_ready(manager, fleet).operation_id).status == "cancelled"
    assert (fleet / "cleaned_lock").exists()


def test_a_cancel_works_when_the_server_ignores_sigint(fleet, manage):
    """A shell starts a background job with SIGINT ignored, and children inherit that."""
    manager = manage(INTERRUPTIBLE, cancel_grace_seconds=LONG)
    before = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        operation_id = started_and_ready(manager, fleet).operation_id
    finally:
        signal.signal(signal.SIGINT, before)
    assert manager.cancel(operation_id).exit_code == 130


def test_a_finished_operation_is_not_signalled(fleet, manage):
    manager = manage("print('{}')")
    snapshot = manager.cancel(start(manager, fleet).operation_id, force=True)
    assert snapshot.status == "succeeded" and not snapshot.cancel_requested
    assert "already ended" in str(snapshot.note)


# ── liveness, restarts, crashes ─────────────────────────────────────────────


def test_a_reused_process_id_is_not_taken_for_the_runner(fleet, manage):
    manager = manage("print('{}')")
    snapshot = start(manager, fleet)
    files = files_of(fleet, snapshot)
    stranger = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        meta = read_json(files.meta) or {}
        write_json(files.meta, {**meta, "runner_pid": stranger.pid, "child_pid": stranger.pid})
        files.exit.unlink()

        crashed = manager.get_status(snapshot.operation_id, wait_seconds=LONG)
        assert (crashed.status, crashed.box_touched) == ("crashed", None)
        assert manager.cancel(snapshot.operation_id, force=True).status == "crashed"
        assert not operations._signal_runner(files, signal.SIGKILL)
        assert stranger.poll() is None
    finally:
        stranger.kill()
        stranger.wait()


def test_a_killed_runner_is_reported_as_a_crash(fleet, manage):
    manager = manage("open('ready', 'w').close(); time.sleep(60)")
    snapshot = started_and_ready(manager, fleet)
    files = files_of(fleet, snapshot)
    meta = read_json(files.meta) or {}
    assert is_locked(files.lock)
    os.kill(meta["runner_pid"], signal.SIGKILL)
    os.killpg(meta["child_pid"], signal.SIGKILL)
    crashed = manager.get_status(snapshot.operation_id, wait_seconds=LONG)
    assert (crashed.status, crashed.ok, crashed.exit_code) == ("crashed", False, None)
    assert crashed.payload()["box_touched"] is None
    assert not is_locked(files.lock)


def test_a_new_server_finds_the_operations_of_the_old_one(fleet, manage):
    old = manage("print('hello', file=sys.stderr); print(json.dumps({'n': 1}))")
    snapshot = start(old, fleet, metadata={"plan_id": "p1"})

    ctx = ToolContext(config=McpConfig(startup_fleet_dir=fleet, startup_fleet_name="demo"))
    found = OperationManager().get_status(snapshot.operation_id, ctx=ctx)
    assert (found.status, found.result, found.metadata) == (
        "succeeded", {"n": 1}, {"plan_id": "p1"},
    )  # fmt: skip
    assert found.log is not None and found.log.lines == ("hello",)
    listed = OperationManager().get_status(ctx=ctx)
    assert [item.operation_id for item in listed] == [snapshot.operation_id]
    assert listed[0].log is None and listed[0].result is None


def test_an_operation_survives_the_death_of_its_server(fleet, tmp_path):
    go = fleet / "go"
    child = tmp_path / "child.py"
    child.write_text(
        "import os, time\n"
        f"while not os.path.exists({str(go)!r}):\n    time.sleep(0.02)\n"
        "print('{\"n\": 1}')\n"
    )
    server_code = f"""
import os, signal, sys
from pathlib import Path
from bay_cli.mcp.config import McpConfig
from bay_cli.mcp.operations import OperationManager
from bay_cli.mcp.registry import ToolContext
manager = OperationManager(command=(sys.executable, "-P", {str(child)!r}))
snapshot = manager.start("bay_up", ["up"], fleet_dir=Path({str(fleet)!r}), mutating=True,
                         wait_seconds=0, ctx=ToolContext(config=McpConfig()))
print(snapshot.operation_id, flush=True)
os.killpg(os.getpgrp(), signal.SIGKILL)
"""
    died = subprocess.run(
        [sys.executable, "-c", server_code], capture_output=True, text=True, start_new_session=True
    )
    assert died.returncode == -signal.SIGKILL
    manager = OperationManager()
    operation_id = died.stdout.strip()
    assert manager.get_status(operation_id, fleet_dir=fleet).status == "running"
    go.touch()
    done = manager.get_status(operation_id, wait_seconds=LONG, fleet_dir=fleet)
    assert (done.status, done.result) == ("succeeded", {"n": 1})


def test_shutdown_stops_reads_and_leaves_changes_alone(fleet, manage):
    manager = manage("time.sleep(60 if 'plan' in sys.argv else 1); print('{}')")
    change = start(manager, fleet, wait_seconds=0)
    read = start(manager, fleet, wait_seconds=0, mutating=False, argv=["plan"])
    manager.on_server_shutdown()
    stopped = manager.get_status(read.operation_id, wait_seconds=LONG)
    assert (stopped.status, stopped.box_touched) == ("cancelled", False)
    assert manager.get_status(change.operation_id, wait_seconds=LONG).status == "succeeded"


def test_a_server_that_exits_stops_its_reads(fleet):
    code = f"""
import sys
from pathlib import Path
from bay_cli.mcp import operations
from bay_cli.mcp.config import McpConfig
from bay_cli.mcp.registry import ToolContext
command = (sys.executable, "-c", "import time; time.sleep(60)")
operations.set_operation_manager(operations.OperationManager(command=command))
snapshot = operations.get_operation_manager().start(
    "bay_plan", ["plan"], fleet_dir=Path({str(fleet)!r}), mutating=False, wait_seconds=0,
    ctx=ToolContext(config=McpConfig()))
print(snapshot.operation_id)
"""
    ended = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    found = OperationManager().get_status(
        ended.stdout.strip(), wait_seconds=LONG, fleet_dir=fleet
    )
    assert (found.status, found.exit_code) == ("cancelled", -signal.SIGTERM)


# ── exit codes ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("printed", ['{"reason": "receipt_unpushed"}', ""])
def test_exit_44_says_that_the_deploy_reached_the_box(printed, fleet, manage):
    snapshot = start(manage(f"print({printed!r}); sys.exit(44)"), fleet)
    assert (snapshot.status, snapshot.exit_code) == ("warning", 44)
    payload = snapshot.payload()
    assert payload["box_touched"] is True and payload["receipt_unpushed"] is True
    assert "receipt_unpushed" in payload["error"]
    assert payload["next_actions"] == ["The operator runs `bay fleet push`. Do not deploy again."]


@pytest.mark.parametrize(
    ("script", "touched"),
    [
        ("print('{\"box_touched\": true}'); sys.exit(1)", True),
        ("print('{\"box_touched\": false}'); sys.exit(1)", False),
        ("print('PLAY [Deploy] ***', file=sys.stderr); sys.exit(2)", True),
        ("sys.exit(43)", False),
        ("sys.exit(1)", None),
    ],
)
def test_a_failure_says_whether_a_box_was_touched(script, touched, fleet, manage):
    snapshot = start(manage(script), fleet)
    assert (snapshot.status, snapshot.box_touched) == ("failed", touched)
    assert snapshot.payload()["box_touched"] is touched
    assert bool(snapshot.next_actions()) is (touched is not False)


# ── one change per fleet ────────────────────────────────────────────────────


def test_a_second_change_on_the_same_fleet_is_refused(fleet, manage):
    script = "open('ready', 'w').close(); time.sleep(60)"
    manager = manage(script, cancel_grace_seconds=LONG)
    first = started_and_ready(manager, fleet)

    link = fleet.parent / "link"
    link.symlink_to(fleet)
    for other, path in ((manager, fleet), (manage(script), link)):  # also another server
        with pytest.raises(McpToolError) as excinfo:
            start(other, path)
        assert code_of(excinfo) == "POLICY_REFUSED"
        assert excinfo.value.data == {
            "reason": "fleet_busy", "operation_id": first.operation_id,
        }  # fmt: skip

    elsewhere = fleet.parent / "other"
    elsewhere.mkdir()
    assert start(manage("print('{}')"), elsewhere).status == "succeeded"
    assert start(manage("print('{}')"), fleet, mutating=False).status == "succeeded"

    manager.cancel(first.operation_id)
    assert start(manage("print('{}')"), fleet).status == "succeeded"


def test_only_one_of_many_simultaneous_changes_starts(fleet, manage):
    managers = [manage("time.sleep(60)") for _ in range(4)]
    barrier = threading.Barrier(len(managers))
    outcomes: list[str] = []

    def go(manager: OperationManager) -> None:
        barrier.wait()
        try:
            outcomes.append(start(manager, fleet, wait_seconds=0).status)
        except McpToolError as exc:
            outcomes.append(str(exc.data["reason"]))

    threads = [threading.Thread(target=go, args=(manager,)) for manager in managers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == ["fleet_busy"] * 3 + ["running"]


def test_a_bay_run_outside_the_server_blocks_a_change(fleet, manage):
    subprocess.run(["git", "init", "-q", str(fleet)], check=True)
    manager = manage("print('{}')")
    with fleetsync.run_lock(fleet, "up", "production"):
        with pytest.raises(McpToolError, match="bay up production") as excinfo:
            start(manager, fleet)
        assert excinfo.value.data == {"reason": "fleet_busy"}
        assert start(manager, fleet, mutating=False).status == "succeeded"
    assert start(manager, fleet).status == "succeeded"


# ── storage ─────────────────────────────────────────────────────────────────


def test_operations_do_not_make_a_fleet_dirty(fleet, manage):
    subprocess.run(["git", "init", "-q", str(fleet)], check=True)
    start(manage("print('{}')"), fleet)
    marker = fleet / ".bay-cache" / ".gitignore"
    assert "\n*\n" in marker.read_text()
    status = subprocess.run(
        ["git", "-C", str(fleet), "status", "--porcelain"], capture_output=True, text=True
    )
    assert status.stdout == "?? bay.fleet.toml\n"

    marker.write_text("mine\n")
    start(manage("print('{}')"), fleet)
    assert marker.read_text() == "mine\n"


def test_an_operation_without_a_fleet_uses_the_runtime_folder(manage, monkeypatch):
    manager = manage("print(json.dumps(sys.argv[1:]))")
    snapshot = start(manager, None)
    assert snapshot.result == ["up", "--json"] and snapshot.fleet is None
    folder = Path(os.environ["XDG_RUNTIME_DIR"]) / "bay-mcp" / "ops"
    assert (folder / f"{snapshot.operation_id}.exit.json").exists()

    monkeypatch.delenv("XDG_RUNTIME_DIR")
    snapshot = start(manager, None)
    assert manager._temp_dir is not None
    assert stat.S_IMODE(manager._temp_dir.stat().st_mode) == 0o700
    assert manager.get_status(snapshot.operation_id).status == "succeeded"


def fake_finished(directory: Path, day: int, size: int = 0, year: int = 2020) -> OpFiles:
    files = OpFiles(directory, f"op-{year}01{day:02d}T000000000-00000000")
    write_json(files.cmd, {"kind": "old", "mutating": False})
    write_json(files.meta, {})
    write_json(files.exit, {"status": "succeeded", "exit_code": 0})
    files.log.write_bytes(b"x" * size)
    return files


def test_old_operations_are_deleted_and_running_ones_stay(fleet, manage):
    slow = manage("open('ready', 'w').close(); time.sleep(60)", cancel_grace_seconds=LONG)
    running = started_and_ready(slow, fleet, mutating=False)
    directory = fleet_ops_dir(fleet)
    finished = [fake_finished(directory, day, year=2090) for day in range(1, 9)]
    crashed = OpFiles(directory, "op-20200101T000000000-00000000")
    write_json(crashed.cmd, {"kind": "old"})
    write_json(crashed.meta, {})

    start(manage("print('{}')", max_kept=3), fleet, mutating=False)
    assert [f.exit.exists() for f in finished] == [False] * 5 + [True] * 3
    assert list(directory.glob(f"{crashed.operation_id}.*")) == []
    assert slow.get_status(running.operation_id).status == "running"


def test_old_operations_are_deleted_by_size(fleet, manage):
    directory = fleet_ops_dir(fleet)
    directory.mkdir(parents=True)
    finished = [fake_finished(directory, day, size=1000) for day in range(1, 5)]
    start(manage("print('{}')", max_kept_bytes=2500), fleet)
    assert [f.cmd.exists() for f in finished] == [False, False, True, True]
    start(manage("print('{}')", max_kept_bytes=1), fleet)
    assert finished[-1].cmd.exists() is False
    assert len(list(directory.glob("*.cmd.json"))) == 2  # the newest old one, and this one


# ── the tools ───────────────────────────────────────────────────────────────


def server(fleet: Path, mode: Any = "deploy") -> BayMcpServer:
    registry = McpRegistry()
    register(registry)
    config = McpConfig(mode=mode, startup_fleet_dir=fleet, startup_fleet_name="demo")
    return BayMcpServer(config, registry=registry)


def call(target: BayMcpServer, name: str, **arguments: Any) -> dict[str, Any]:
    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    reply = target.handle_message(message)
    assert reply is not None
    result: dict[str, Any] = reply["result"]
    return result


def test_modes_and_annotations(fleet):
    tools = {
        mode: {tool.name for tool in server(fleet, mode).registry.list_tools(mode)}
        for mode in ("knowledge", "read-only", "deploy")
    }
    assert tools == {
        "knowledge": set(),
        "read-only": {"bay_op_status", "bay_op_cancel"},
        "deploy": {"bay_op_status", "bay_op_cancel"},
    }
    refused = call(server(fleet, "knowledge"), "bay_op_cancel", operation_id=new_operation_id())
    assert refused["structuredContent"]["error"]["code"] == "MUTATION_DISABLED"
    for mode, destructive in (("read-only", False), ("deploy", True)):
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        listed = server(fleet, mode).handle_message(message)["result"]["tools"]
        hints = {tool["name"]: tool["annotations"] for tool in listed}["bay_op_cancel"]
        assert hints == {"readOnlyHint": not destructive, "destructiveHint": destructive}


def test_the_status_tool_lists_and_shows(fleet, manage):
    manager = manage("print('oops', file=sys.stderr); sys.exit(1)")
    set_operation_manager(manager)
    assert call(server(fleet), "bay_op_status")["structuredContent"] == {
        "ok": True, "operations": [],
    }  # fmt: skip
    ids = [start(manager, fleet).operation_id for _ in range(2)]
    listed = call(server(fleet), "bay_op_status", fleet="demo")["structuredContent"]["operations"]
    assert [item["operation_id"] for item in listed] == ids[::-1]
    assert "lines" not in listed[0]

    shown = call(server(fleet), "bay_op_status", operation_id=ids[0])
    assert shown["isError"] is False  # the question was answered
    assert shown["structuredContent"]["ok"] is False
    assert shown["structuredContent"]["lines"] == ["oops"]


def test_the_cancel_tool(fleet, manage):
    manager = manage(INTERRUPTIBLE, cancel_grace_seconds=LONG)
    set_operation_manager(manager)
    operation_id = started_and_ready(manager, fleet).operation_id
    result = call(server(fleet), "bay_op_cancel", operation_id=operation_id)
    assert result["structuredContent"]["status"] == "cancelled"
    assert (fleet / "cleaned_lock").exists()


@pytest.mark.parametrize(
    ("arguments", "code"),
    [
        ({"operation_id": "../../etc/passwd"}, "VALIDATION_ERROR"),
        ({"operation_id": "op-20260101T000000000-0000000\n"}, "VALIDATION_ERROR"),
        ({"operation_id": "op-20260101T000000000-00000000"}, "NOT_FOUND"),
        ({"operation_id": "x", "wait_seconds": 46}, "VALIDATION_ERROR"),
        ({"max_lines": 501}, "VALIDATION_ERROR"),
        ({"fleet": "other"}, "FLEET_OUT_OF_BOUNDS"),
    ],
)
def test_bad_arguments(arguments, code, fleet):
    result = call(server(fleet), "bay_op_status", **arguments)
    assert result["isError"] is True
    assert result["structuredContent"]["error"]["code"] == code


def test_a_pinned_server_does_not_see_another_fleet(fleet, manage):
    other = fleet.parent / "other"
    other.mkdir()
    operation_id = start(manage("print('{}')"), other).operation_id
    set_operation_manager(OperationManager())
    result = call(server(fleet), "bay_op_status", operation_id=operation_id)
    assert result["structuredContent"]["error"]["code"] == "NOT_FOUND"


def test_the_tools_share_one_manager():
    set_operation_manager(None)
    assert get_operation_manager() is get_operation_manager()
