"""Runs ``bay`` as a child process: short commands in place, long ones detached.

:func:`run_bay_cli` runs a short command and waits for it. A long one gets a *runner*,
a small process of its own that outlives the server::

    python -P -m bay_cli.mcp.runner --op-dir <dir> --op-id <id>

The runner is the only writer of an operation's files (:class:`OpFiles`):

``.cmd.json``     what to run; written by the server, read once by the runner
``.lock``         held with ``flock`` while the command runs, so it proves liveness
``.meta.json``    process ids, and when a cancel arrived
``.log``          progress and Ansible output, scrubbed before it is written
``.stdout.json``  the command's JSON document, scrubbed
``.exit.json``    the outcome; written before the lock is released

Every child starts with ``-P``: its working directory is a fleet, and without ``-P`` a
``typer.py`` in that folder would run as code.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, Final, Literal

from bay_cli.mcp.config import capture_runtime_env_secrets
from bay_cli.mcp.protocol import (
    CANCELLED,
    DENYLISTED_OPERATION,
    INTERNAL_ERROR,
    VALIDATION_ERROR,
    McpToolError,
)
from bay_cli.mcp.scrub import SecretScrubber, strip_ansi

BAY_COMMAND: Final[tuple[str, ...]] = (sys.executable, "-P", "-m", "bay_cli")

#: Options that switch off a Bay safety check. No tool may pass one, whatever its own
#: argument checks say.
FORBIDDEN_FLAGS: Final = frozenset(
    {
        "--force",
        "--force-code",
        "--allow-dirty",
        "--allow-older-bay",
        "--allow-unsupported",
        "--take-over",
        "--skip-validate",
        "--no-push",
        "--permanent",
    }
)

#: ``bay up`` and ``bay rollback``: the deploy worked, the receipt is not on the remote.
EXIT_RECEIPT_UNPUSHED: Final = 44
#: Refused before any box: fleet not in sync, claim refused, fleet busy, Bay too old.
_EXITS_BEFORE_THE_BOX: Final = frozenset({41, 42, 43, 45})

#: After a cancel, ``bay`` puts the fleet back, which includes a ``git fetch``. The
#: runner sends SIGTERM only when that takes longer than this.
INTERRUPT_GRACE_SECONDS: Final = 60.0
#: How long to read on after the command ended, when a grandchild keeps the pipe open.
_DRAIN_SECONDS: Final = 5.0
_MAX_CAPTURE_BYTES: Final = 16 * 1024 * 1024
_MAX_LINE_BYTES: Final = 256 * 1024
_LINE_CUT: Final = b" [line truncated]"

#: Instead of output that could not be scrubbed. The exit code is still the real one.
SCRUB_FAILED: Final = "[output dropped: the scrubber failed]"

_PLAY_RE: Final = re.compile(r"PLAY \[")
#: How ``bay deploy`` says which choice it made about the infrastructure roles.
_INFRA_RE: Final = re.compile(r"\bInfrastructure (?:(?P<runs>changes detected)|unchanged)\b")

OperationStatus = Literal["running", "succeeded", "warning", "failed", "cancelled", "crashed"]


# ── the command line ────────────────────────────────────────────────────────


def bay_args(
    verb: str, *positionals: str, options: Mapping[str, str | int | bool | None] | None = None
) -> list[str]:
    """Arguments in the one safe shape: verb, ``--opt=value``, ``--``, positionals.

    ``True`` adds a bare flag; ``False`` and ``None`` leave the option out.
    """
    args = verb.split()
    for name, value in (options or {}).items():
        if value is None or value is False:
            continue
        args.append(f"--{name}" if value is True else f"--{name}={value}")
    return [*args, "--", *positionals] if positionals else args


def check_bay_args(args: Sequence[str]) -> list[str]:
    """``args`` unchanged, or an error when they could go around a Bay safety check."""
    if not args or args[0].startswith("-"):
        raise McpToolError(VALIDATION_ERROR, "a bay command starts with its verb")
    for arg in args:
        flag = arg.partition("=")[0]
        if "\0" in arg:
            raise McpToolError(VALIDATION_ERROR, "an argument contains a NUL character")
        if flag in FORBIDDEN_FLAGS:
            raise McpToolError(
                DENYLISTED_OPERATION,
                f"{flag} is not available over MCP: it switches off a Bay safety check",
                hint="Fix what the check reports, or give the operator the `bay` command.",
                data={"flag": flag},
            )
        if flag == "--fleet":
            raise McpToolError(DENYLISTED_OPERATION, "the fleet comes from `fleet_dir`")
        if arg.startswith("-") and not arg.startswith("--"):
            # `-f` is `--force` on some verbs.
            raise McpToolError(DENYLISTED_OPERATION, "short options are not available over MCP")
    return list(args)


def bay_argv(
    args: Sequence[str],
    fleet_dir: Path | None = None,
    *,
    command: Sequence[str] = BAY_COMMAND,
) -> list[str]:
    """The full command line of one ``bay`` run. ``args`` starts with the verb."""
    fleet = [] if fleet_dir is None else [f"--fleet={fleet_dir}"]
    return [*command, *fleet, *check_bay_args(args)]


def child_env() -> dict[str, str]:
    """This process's environment, made safe for a child whose output is scrubbed by line."""
    env = dict(os.environ)
    # An empty or relative entry means the working directory, which `-P` just excluded.
    entries = env.pop("PYTHONPATH", "").split(os.pathsep)
    absolute = [entry for entry in entries if os.path.isabs(entry)]
    if absolute:
        env["PYTHONPATH"] = os.pathsep.join(absolute)
    # Rich wraps at 80 columns without a terminal, and half a secret is not recognised.
    # Typer draws its error boxes over the full width, so it gets its own limit.
    env.update(PYTHONUNBUFFERED="1", COLUMNS="4096", TERMINAL_WIDTH="120")
    return env


# ── child output ────────────────────────────────────────────────────────────


def _scrub_text(scrubber: SecretScrubber, text: str) -> str:
    """Never raises, and never returns text that was not scrubbed."""
    try:
        return scrubber.scrub_text(text)
    except Exception:  # noqa: BLE001 - the command ran, and its outcome must not get lost
        return SCRUB_FAILED


def _scrub_payload(scrubber: SecretScrubber, document: Any) -> Any:
    """As :func:`_scrub_text`, for a JSON document."""
    try:
        return scrubber.scrub_payload(document)
    except Exception:  # noqa: BLE001 - as above
        return SCRUB_FAILED


def parse_json_document(text: str) -> dict[str, Any] | list[Any] | None:
    """The object or array that is all of ``text``, else None."""
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict | list) else None


def _iter_lines(stream: IO[bytes]) -> Iterator[bytes]:
    """Complete lines without their ``\\n``. The end of an over-long line is dropped."""
    rest = b""
    cut = False
    while chunk := stream.read(65536):
        *lines, rest = (rest + chunk).split(b"\n")
        for line in lines:
            if not cut:
                yield _bounded(line)
            cut = False
        if cut:
            rest = b""
        elif len(rest) > _MAX_LINE_BYTES:
            yield _bounded(rest)
            rest, cut = b"", True
    if rest:
        yield _bounded(rest)


def _bounded(line: bytes) -> bytes:
    if len(line) <= _MAX_LINE_BYTES:
        return line
    # Up to a space: the word at the cut may be the first half of a secret.
    return line[:_MAX_LINE_BYTES].rpartition(b" ")[0] + _LINE_CUT


class _Capture(threading.Thread):
    """Reads a pipe to its end and keeps the first :data:`_MAX_CAPTURE_BYTES`."""

    def __init__(self, stream: IO[bytes]) -> None:
        super().__init__(daemon=True)
        self._stream = stream
        self._data = bytearray()
        self.start()

    def run(self) -> None:
        while chunk := self._stream.read(65536):
            self._data += chunk[: _MAX_CAPTURE_BYTES - len(self._data)]

    def text(self) -> str:
        """What arrived. Waits a little for the end of the pipe."""
        self.join(_DRAIN_SECONDS)
        return bytes(self._data).decode("utf-8", errors="replace")


class _LogPump(threading.Thread):
    """Copies a pipe to the log file: whole lines, scrubbed, one ``write`` each."""

    def __init__(self, stream: IO[bytes], fd: int, scrubber: SecretScrubber) -> None:
        super().__init__(daemon=True)
        self._stream = stream
        self._fd = fd
        self._scrubber = scrubber.stream()
        self.saw_play = False
        #: Whether ``bay deploy`` included the infrastructure roles. None: it did not say.
        self.infra_roles: bool | None = None
        self.start()

    def run(self) -> None:
        for raw in _iter_lines(self._stream):
            line = strip_ansi(raw.decode("utf-8", errors="replace").rstrip("\r"))
            self.saw_play = self.saw_play or _PLAY_RE.match(line) is not None
            if self.infra_roles is None and not self.saw_play:
                choice = _INFRA_RE.search(line)
                self.infra_roles = None if choice is None else choice["runs"] is not None
            try:
                clean = self._scrubber.feed(line + "\n")
            except Exception:  # noqa: BLE001 - never write a line that was not scrubbed
                clean = "[line dropped: the scrubber failed]\n"
            # A full disk must not stop the reading: the command would block on its pipe.
            with contextlib.suppress(OSError):
                _write_all(self._fd, clean.encode("utf-8"))


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def _spawn(
    argv: Sequence[str], cwd: str | None, *, stdout: int, stderr: int
) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        list(argv),
        stdin=subprocess.DEVNULL,
        stdout=stdout,
        stderr=stderr,
        bufsize=0,
        cwd=cwd,
        env=child_env(),
        close_fds=True,
        start_new_session=True,
    )


def _signal_group(process: subprocess.Popen[bytes], signum: int) -> None:
    """Signal ``bay`` and what it started, as Ctrl-C in a terminal does.

    With SIGINT for ``bay`` alone, Python would SIGKILL the ``git`` or Ansible that
    ``bay`` waits for, and a killed ``git`` leaves its ``index.lock`` behind.

    Only for a process that was not waited for yet, so its id cannot be another one's.
    """
    with contextlib.suppress(OSError):
        os.killpg(process.pid, signum)


# ── short commands ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class CliRunResult:
    """One finished ``bay`` command. All text and data in it is scrubbed."""

    exit_code: int
    payload: Any
    stdout: str
    stderr: str
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


def run_bay_cli(
    args: Sequence[str],
    *,
    fleet_dir: Path | None = None,
    expect_json: bool = True,
    timeout_seconds: float = 120.0,
    scrubber: SecretScrubber | None = None,
    cancel_event: threading.Event | None = None,
    command: Sequence[str] = BAY_COMMAND,
) -> CliRunResult:
    """Run a short read-only ``bay`` command and wait for it.

    ``args`` starts with the verb (see :func:`bay_args`); the fleet goes into
    ``fleet_dir``. With ``expect_json`` an exit code of 0 needs a JSON document on
    stdout: without one this raises, because a command that printed nothing proved
    nothing. A failed command comes back as a result, with ``payload`` when it printed one.
    """
    argv = bay_argv(args, fleet_dir, command=command)
    clean = scrubber or SecretScrubber(capture_runtime_env_secrets())
    cancelled = cancel_event or threading.Event()
    try:
        process = _spawn(
            argv,
            None if fleet_dir is None else str(fleet_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        raise McpToolError(INTERNAL_ERROR, f"cannot start bay: {exc.strerror}") from exc
    assert process.stdout is not None and process.stderr is not None
    out, err = _Capture(process.stdout), _Capture(process.stderr)

    deadline = time.monotonic() + timeout_seconds
    timed_out = False
    while process.poll() is None:
        timed_out = time.monotonic() >= deadline
        if timed_out or cancelled.wait(0.02):
            _stop(process)
            break
    if cancelled.is_set() and not timed_out:
        raise McpToolError(CANCELLED, f"bay {args[0]} was cancelled")

    raw = out.text()
    document = parse_json_document(raw) if expect_json else None
    result = CliRunResult(
        exit_code=process.returncode,
        payload=_scrub_payload(clean, document),
        stdout=_scrub_text(clean, raw),
        stderr=_scrub_text(clean, err.text()),
        timed_out=timed_out,
    )
    if result.ok and expect_json and document is None:
        raise McpToolError(
            INTERNAL_ERROR,
            f"bay {args[0]} exited with 0 but produced no JSON output",
            data={"stdout": result.stdout[-1000:], "stderr": result.stderr[-1000:]},
        )
    return result


def _stop(process: subprocess.Popen[bytes]) -> None:
    """End a child: Ctrl-C first, so ``bay`` releases its locks, then SIGKILL."""
    _signal_group(process, signal.SIGINT)
    try:
        process.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        _signal_group(process, signal.SIGKILL)
        process.wait()


# ── the files of one operation ──────────────────────────────────────────────

_OP_ID_RE: Final = re.compile(r"op-\d{8}T\d{9}-[0-9a-f]{8}")


def new_operation_id() -> str:
    """A new id. Ids sort by the time they were made."""
    now = datetime.now(UTC)
    return f"op-{now:%Y%m%dT%H%M%S}{now.microsecond // 1000:03d}-{secrets.token_hex(4)}"


def is_operation_id(value: object) -> bool:
    """True for an id of :func:`new_operation_id`, which is also a safe file name."""
    return isinstance(value, str) and _OP_ID_RE.fullmatch(value) is not None


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


@dataclass(frozen=True)
class OpFiles:
    """Where one operation keeps its state."""

    directory: Path
    operation_id: str

    def _path(self, suffix: str) -> Path:
        return self.directory / f"{self.operation_id}.{suffix}"

    @property
    def cmd(self) -> Path:
        return self._path("cmd.json")

    @property
    def meta(self) -> Path:
        return self._path("meta.json")

    @property
    def exit(self) -> Path:
        return self._path("exit.json")

    @property
    def stdout(self) -> Path:
        return self._path("stdout.json")

    @property
    def log(self) -> Path:
        return self._path("log")

    @property
    def lock(self) -> Path:
        return self._path("lock")

    def all(self) -> tuple[Path, ...]:
        """Every file, ``cmd.json`` last: without it the operation is not listed."""
        return (self.lock, self.log, self.stdout, self.exit, self.meta, self.cmd)


def write_private(path: Path, text: str) -> None:
    """Replace ``path`` in one step with a ``0600`` file."""
    tmp = path.with_name(f"{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    try:
        try:
            _write_all(fd, text.encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def write_json(path: Path, data: Any) -> None:
    write_private(path, json.dumps(data) + "\n")


def read_json(path: Path) -> dict[str, Any] | None:
    """The JSON object in ``path``, or None when it is missing or not one."""
    try:
        value = parse_json_document(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None
    return value if isinstance(value, dict) else None


def is_locked(path: Path) -> bool:
    """True while a runner holds ``path``.

    The kernel drops the lock with the process, so this cannot mistake an unrelated
    process with a reused id for the runner. The probe is a shared lock: probes never
    block each other, and a runner that starts at that moment tries again.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def take_lock(path: Path, seconds: float) -> int | None:
    """A descriptor that holds ``path`` exclusively, or None after ``seconds``."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    deadline = time.monotonic() + seconds
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() >= deadline:
                os.close(fd)
                return None
            time.sleep(0.02)


# ── the detached runner ─────────────────────────────────────────────────────


class _StopRequests:
    """Turns signals to the runner into a step of the ladder SIGINT, SIGTERM, SIGKILL.

    The handler only counts. The main loop sends the signal, because only there it is
    certain that the child was not waited for yet.
    """

    LADDER: Final = (signal.SIGINT, signal.SIGTERM, signal.SIGKILL)

    def __init__(self) -> None:
        self.step = 0

    def install(self) -> None:
        # A handler also undoes an inherited SIG_IGN: exec resets a handled signal to
        # its default in the child, and only then does Python raise KeyboardInterrupt.
        signal.signal(signal.SIGINT, self._on_signal)
        signal.signal(signal.SIGTERM, self._on_signal)

    def _on_signal(self, signum: int, _frame: object) -> None:
        if signum == signal.SIGINT:
            self.step = max(self.step, 1)  # a second one must not cut the cleanup short
        else:
            self.escalate()

    def escalate(self) -> None:
        self.step = 2 if self.step < 2 else 3


def _supervise(
    process: subprocess.Popen[bytes],
    requests: _StopRequests,
    files: OpFiles,
    meta: dict[str, Any],
    grace: float,
) -> int:
    """Wait for the child and pass on the stop requests. Returns its exit code."""
    sent = 0
    deadline = float("inf")
    while True:
        try:
            return process.wait(timeout=0.1)
        except subprocess.TimeoutExpired:
            pass
        if sent == 1 and time.monotonic() >= deadline:
            requests.escalate()
        if requests.step > sent:
            sent = requests.step
            deadline = time.monotonic() + grace
            _signal_group(process, requests.LADDER[sent - 1])
            meta.setdefault("cancel_requested_at", now_iso())
            meta["last_signal"] = requests.LADDER[sent - 1].name
            with contextlib.suppress(OSError):
                write_json(files.meta, meta)


def _outcome(
    exit_code: int,
    document: dict[str, Any] | list[Any] | None,
    *,
    mutating: bool,
    expect_json: bool,
    cancelled: bool,
    saw_play: bool,
) -> dict[str, Any]:
    """What the exit code means. ``box_touched`` is None when nobody can tell."""
    unpushed = mutating and exit_code == EXIT_RECEIPT_UNPUSHED
    status: OperationStatus
    error: str | None = None
    if unpushed:
        status = "warning"
        error = "deployed, but the receipt is not on the fleet's remote yet (receipt_unpushed)"
    elif exit_code == 0 and expect_json and document is None:
        status = "failed"
        error = "command produced no JSON output"
    elif exit_code == 0:
        status = "succeeded"
    else:
        status = "cancelled" if cancelled else "failed"
        error = f"bay exited with code {exit_code}"
        if exit_code < 0:
            error = f"bay was stopped by signal {-exit_code}"
        reported = document.get("error") if isinstance(document, dict) else None
        if isinstance(reported, str) and reported:
            error = f"{error}: {reported}"

    reported_touch = document.get("box_touched") if isinstance(document, dict) else None
    box_touched: bool | None = None
    if unpushed:
        box_touched = True
    elif not mutating:
        box_touched = False
    elif isinstance(reported_touch, bool):
        box_touched = reported_touch
    elif status == "succeeded" or saw_play:
        box_touched = True
    elif exit_code in _EXITS_BEFORE_THE_BOX:
        box_touched = False
    return {
        "exit_code": exit_code,
        "status": status,
        "error": error,
        "box_touched": box_touched,
        "receipt_unpushed": unpushed,
    }


def _run_command(
    files: OpFiles, spec: Mapping[str, Any], meta: dict[str, Any], requests: _StopRequests
) -> dict[str, Any]:
    """Run the command of ``spec`` to its end. Returns its outcome."""
    argv = [str(arg) for arg in spec["argv"]]
    for arg in argv:
        if arg.partition("=")[0] in FORBIDDEN_FLAGS:
            raise ValueError(f"refused to run a command with {arg.partition('=')[0]}")
    expect_json = bool(spec["expect_json"])
    scrubber = SecretScrubber(capture_runtime_env_secrets())
    log_fd = os.open(
        files.log, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC, 0o600
    )
    # Without a JSON document, stdout is progress too. One shared pipe keeps the order.
    process = _spawn(
        argv,
        spec.get("cwd"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE if expect_json else subprocess.STDOUT,
    )
    assert process.stdout is not None
    capture = _Capture(process.stdout) if expect_json else None
    pump = _LogPump(process.stderr or process.stdout, log_fd, scrubber)

    # From here on nothing may raise before the child ended: it would run unwatched.
    meta["child_pid"] = process.pid
    with contextlib.suppress(OSError):
        write_json(files.meta, meta)
    grace = float(spec.get("interrupt_grace_seconds", INTERRUPT_GRACE_SECONDS))
    exit_code = _supervise(process, requests, files, meta, grace)
    pump.join(_DRAIN_SECONDS)

    document: dict[str, Any] | list[Any] | None = None
    if capture is not None:
        raw = capture.text()
        document = parse_json_document(raw)
        if document is None:
            text = _scrub_text(scrubber, raw)
        else:
            text = json.dumps(_scrub_payload(scrubber, document))
        with contextlib.suppress(OSError):
            write_private(files.stdout, text)
    outcome = _outcome(
        exit_code,
        document,
        mutating=bool(spec["mutating"]),
        expect_json=expect_json,
        cancelled=requests.step > 0,
        saw_play=pump.saw_play,
    )
    if outcome["error"]:
        outcome["error"] = _scrub_text(scrubber, outcome["error"])
    return {**outcome, "infra_roles": pump.infra_roles}


def run_operation(op_dir: Path, op_id: str) -> int:
    """The life of a runner: take the lock, run the command, write the outcome."""
    files = OpFiles(op_dir, op_id)
    requests = _StopRequests()
    requests.install()  # before the lock, because whoever sees the lock may send a signal
    lock_fd = take_lock(files.lock, seconds=5.0)
    if lock_fd is None:
        print(f"operation {op_id} already has a runner", file=sys.stderr)
        return 1
    try:
        meta: dict[str, Any] = {"operation_id": op_id, "runner_pid": os.getpid()}
        meta["started_at"] = now_iso()
        write_json(files.meta, meta)
        try:
            spec = read_json(files.cmd)
            if spec is None:
                raise ValueError("the command file is missing or damaged")
            outcome = _run_command(files, spec, meta, requests)
        except Exception as exc:  # noqa: BLE001 - the server must learn why
            ran = "child_pid" in meta
            what = "the runner failed after bay ran" if ran else "bay did not start"
            outcome = {
                "exit_code": None,
                "status": "failed",
                "error": f"{what}: {type(exc).__name__}: {exc}",
                "box_touched": None if ran else False,
                "receipt_unpushed": False,
            }
        write_json(files.exit, {**outcome, "finished_at": now_iso()})
    finally:
        os.close(lock_fd)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -P -m bay_cli.mcp.runner")
    parser.add_argument("--op-dir", type=Path, required=True)
    parser.add_argument("--op-id", required=True)
    options = parser.parse_args(argv)
    if not is_operation_id(options.op_id):
        parser.error("--op-id is not an operation id")
    return run_operation(options.op_dir, options.op_id)


if __name__ == "__main__":
    sys.exit(main())
