"""Long ``bay`` commands: start, wait a little, then hand out an id to ask about.

:class:`OperationManager` starts one detached runner per operation
(:mod:`bay_cli.mcp.runner`) and reads the files that runner writes. It keeps no state
that matters in memory, so a new server finds the operations of the old one, and a
deploy goes on when the client closes the server.
"""
from __future__ import annotations

import atexit
import contextlib
import fcntl
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final, Literal, overload

from bay_cli.context import cache_dir_for
from bay_cli.errors import BayError
from bay_cli.mcp.config import fleet_display_name, registered_fleets
from bay_cli.mcp.protocol import (
    INTERNAL_ERROR,
    NOT_FOUND,
    POLICY_REFUSED,
    VALIDATION_ERROR,
    McpToolError,
    to_jsonable,
)
from bay_cli.mcp.registry import ToolContext
from bay_cli.mcp.runner import (
    BAY_COMMAND,
    INTERRUPT_GRACE_SECONDS,
    OperationStatus,
    OpFiles,
    bay_argv,
    check_bay_args,
    child_env,
    is_locked,
    is_operation_id,
    new_operation_id,
    now_iso,
    read_json,
    take_lock,
    write_json,
)

#: Running read-only operations per fleet. Each one is a detached process, so without a
#: limit an agent that starts them in a loop fills the machine.
MAX_RUNNING_READS: Final = 4
#: Below the 60 seconds after which some clients give up on a tool call.
MAX_WAIT_SECONDS: Final = 45.0
DEFAULT_WAIT_SECONDS: Final = 25.0
MAX_LOG_LINES: Final = 500
#: How long a cancel waits for the command to end before it answers.
CANCEL_GRACE_SECONDS: Final = 5.0

MAX_KEPT_OPERATIONS: Final = 50
MAX_KEPT_BYTES: Final = 50 * 1024 * 1024
_MAX_LISTED: Final = 20
_TAIL_LINES: Final = 20
_POLL_SECONDS: Final = 0.1
#: A runner needs about 0.1 seconds to take its lock. This is for a very busy machine.
_START_SECONDS: Final = 20.0

#: One answer holds 20,000 characters. The server cuts what does not fit, and cut log
#: lines would make ``next_line`` wrong, so the lines stay well below their share.
_LOG_CHARS: Final = 14_000
_LOG_CHARS_WITH_RESULT: Final = 7_000
_LOG_LINE_CHARS: Final = 2_000

_MILESTONE_RE: Final = re.compile(r"(?:PLAY|TASK|RUNNING HANDLER) \[|PLAY RECAP\b")

#: ``bay plan`` as an operation: the tool's name for it, and the plain verb.
PLAN_KINDS: Final = frozenset({"bay_plan", "plan"})

_State = Literal["running", "finished", "crashed"]


# ── the log ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class LogWindow:
    """Some lines of a log. ``next_line`` is the ``after_line`` of the next page."""

    lines: tuple[str, ...]
    after_line: int
    total_lines: int
    next_line: int
    last_milestone: str | None
    play_recap: dict[str, dict[str, int]]

    @property
    def has_more(self) -> bool:
        return self.next_line < self.total_lines


def _complete_lines(data: bytes) -> list[str]:
    """The lines that end in ``\\n``. The runner may be writing the last one right now."""
    return data.decode("utf-8", errors="replace").split("\n")[:-1]


def _milestone(line: str) -> str | None:
    return line.rstrip(" *") if _MILESTONE_RE.match(line) else None


def read_log(path: Path, after_line: int | None, max_lines: int, max_chars: int) -> LogWindow:
    """Up to ``max_lines`` lines after line ``after_line``; None means the last lines."""
    from bay_cli.commands.output import play_recap

    try:
        lines = _complete_lines(path.read_bytes())
    except OSError:
        lines = []
    total = len(lines)
    start = max(0, total - max_lines) if after_line is None else min(after_line, total)
    shown: list[str] = []
    for line in lines[start : start + max_lines]:
        if len(line) > _LOG_LINE_CHARS:
            line = line[:_LOG_LINE_CHARS] + "…[line cut]"
        max_chars -= len(json.dumps(line, ensure_ascii=False)) + 1
        if max_chars < 0:
            break
        shown.append(line)
    recap = next((i for i, line in enumerate(lines) if line.startswith("PLAY RECAP")), total)
    return LogWindow(
        lines=tuple(shown),
        after_line=start,
        total_lines=total,
        next_line=start + len(shown),
        last_milestone=next(filter(None, map(_milestone, reversed(lines))), None),
        play_recap=play_recap("\n".join(lines[recap:])),
    )


class _ProgressReporter:
    """Reports each new ``PLAY`` and ``TASK`` of a growing log, while its caller polls."""

    def __init__(self, path: Path, ctx: ToolContext) -> None:
        self._path = path
        self._ctx = ctx
        self._offset = 0
        self._count = 0

    def poll(self) -> None:
        try:
            with open(self._path, "rb") as handle:
                handle.seek(self._offset)
                data = handle.read()
        except OSError:
            return
        self._offset += data.rfind(b"\n") + 1
        for milestone in filter(None, map(_milestone, _complete_lines(data))):
            self._count += 1
            self._ctx.progress(self._count, None, milestone)


# ── what a tool gets ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class OperationSnapshot:
    """One operation at one moment."""

    operation_id: str
    kind: str
    status: OperationStatus
    mutating: bool
    started_at: str
    elapsed_seconds: float
    fleet: str | None = None
    exit_code: int | None = None
    #: None: nobody can tell, so look at the box before you act.
    box_touched: bool | None = None
    #: Whether `bay deploy` chose to run the infrastructure roles. None: it did not say.
    infra_roles: bool | None = None
    receipt_unpushed: bool = False
    finished_at: str | None = None
    cancel_requested: bool = False
    error: str | None = None
    note: str | None = None
    result: Any = None
    log: LogWindow | None = None
    metadata: Mapping[str, Any] | None = None

    @property
    def ok(self) -> bool:
        """False when the command failed. A receipt that was not pushed is no failure:
        the deploy worked, and a second one is the wrong reaction."""
        return self.status in ("running", "succeeded", "warning")

    def next_actions(self) -> list[str]:
        if self.status == "running":
            after = f", after_line={self.log.next_line}" if self.log else ""
            call = f'operation_id="{self.operation_id}", wait_seconds={MAX_WAIT_SECONDS:.0f}'
            return [f"bay_op_status({call}{after})"]
        if self.receipt_unpushed:
            return ["The operator runs `bay fleet push`. Do not deploy again."]
        if self.mutating and not self.ok and self.box_touched is not False:
            return ["Check what runs on the box with bay_status before you try again."]
        return []

    def payload(self) -> dict[str, Any]:
        """The snapshot as tool output."""
        data: dict[str, Any] = {
            "ok": self.ok,
            "operation_id": self.operation_id,
            "kind": self.kind,
            "status": self.status,
            "fleet": self.fleet,
            "mutating": self.mutating,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed_seconds": self.elapsed_seconds,
            "exit_code": self.exit_code,
            "error": self.error,
            "note": self.note,
            "cancel_requested": self.cancel_requested or None,
            "infra_roles": self.infra_roles,
            "metadata": dict(self.metadata) if self.metadata else None,
        }
        if self.log is not None:
            data["last_milestone"] = self.log.last_milestone
            data["play_recap"] = self.log.play_recap or None
            data["lines"] = list(self.log.lines)
            data["after_line"] = self.log.after_line
            data["next_line"] = self.log.next_line
            data["total_lines"] = self.log.total_lines
            data["has_more"] = self.log.has_more
        data["result"] = self.result
        data["next_actions"] = self.next_actions() or None
        payload = {key: value for key, value in data.items() if value is not None}
        if self.status != "running":
            payload["box_touched"] = self.box_touched  # null is an answer: unknown
            payload["receipt_unpushed"] = self.receipt_unpushed
        return payload


# ── folders ─────────────────────────────────────────────────────────────────


def fleet_ops_dir(fleet_dir: Path) -> Path:
    """Where the operations of a fleet live, the same for every path to that fleet."""
    return cache_dir_for(fleet_dir.resolve()) / "mcp-ops"


def _runtime_ops_dir() -> Path | None:
    """Where operations without a fleet live, when this user has a runtime folder."""
    base = os.environ.get("XDG_RUNTIME_DIR", "")
    return Path(base) / "bay-mcp" / "ops" if os.path.isabs(base) else None


def _make_private(directory: Path) -> None:
    """Create ``directory`` with mode ``0700``, or make sure that it is ours and private."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise PermissionError(f"{directory} is not a folder of this user")
    if stat.S_IMODE(info.st_mode) != 0o700:
        directory.chmod(0o700)


def _ignore_cache(fleet_dir: Path) -> None:
    """Hide ``.bay-cache`` from git, as :mod:`bay_cli.reposource` does.

    An older fleet does not have it in its own ``.gitignore``. A log there would make
    the fleet dirty, and ``bay up`` refuses a dirty fleet.
    """
    marker = cache_dir_for(fleet_dir) / ".gitignore"
    if not marker.is_file():
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("# Bay caches; never committed.\n*\n", encoding="utf-8")


def _operations(directory: Path) -> list[OpFiles]:
    """Every operation in ``directory``, newest first."""
    ids = (path.name.removesuffix(".cmd.json") for path in directory.glob("op-*.cmd.json"))
    return [OpFiles(directory, op_id) for op_id in sorted(filter(is_operation_id, ids))[::-1]]


def _files_of(files: OpFiles) -> list[Path]:
    """Every file on the disk, ``cmd.json`` last: without it the operation is gone."""
    paths = files.directory.glob(f"{files.operation_id}.*")
    return sorted(paths, key=lambda path: path == files.cmd)


def _remove(files: OpFiles) -> None:
    for path in _files_of(files):
        path.unlink(missing_ok=True)


# ── state ───────────────────────────────────────────────────────────────────


def _state(files: OpFiles) -> tuple[_State, dict[str, Any]]:
    """Whether the operation runs, and its exit record when it ended."""
    done = read_json(files.exit)
    if done is None:
        if is_locked(files.lock):
            return "running", {}
        done = read_json(files.exit)  # it may have ended between the two looks
    if done is not None:
        return "finished", done
    with contextlib.suppress(OSError):
        if not files.meta.exists() and time.time() - files.cmd.stat().st_mtime < _START_SECONDS:
            return "running", {}  # the runner is still starting
    return "crashed", {}


def _is_running(files: OpFiles) -> bool:
    return _state(files)[0] == "running"


def _wait_for_end(
    files: OpFiles,
    seconds: float,
    cancel_event: threading.Event | None = None,
    on_poll: Callable[[], None] | None = None,
) -> None:
    """Return when the operation ended, the time is over, or the call was cancelled."""
    stop = cancel_event or threading.Event()
    deadline = time.monotonic() + seconds
    while _is_running(files):
        if on_poll is not None:
            on_poll()
        left = deadline - time.monotonic()
        if left <= 0 or stop.wait(min(left, _POLL_SECONDS)):
            return


def _signal_runner(files: OpFiles, signum: signal.Signals) -> bool:
    """Signal the runner of a live operation. False when it is not alive.

    The process id comes from a file, so it may belong to another process by now. The
    lock decides: a runner that still holds it after the id was opened is the process
    behind that id.
    """
    pid = (read_json(files.meta) or {}).get("runner_pid")
    if not isinstance(pid, int) or pid <= 1:
        return False
    try:
        if not hasattr(os, "pidfd_open"):  # not Linux: a tiny window stays open
            if not is_locked(files.lock):
                return False
            os.kill(pid, signum)
            return True
        handle = os.pidfd_open(pid)
        try:
            if not is_locked(files.lock):
                return False
            signal.pidfd_send_signal(handle, signum)
        finally:
            os.close(handle)
    except ProcessLookupError:
        return False
    return True


def _is_plan_verdict(document: Any, exit_code: object) -> bool:
    """True when ``bay plan`` made a plan and its exit code only repeats the verdict.

    So 10 (approve), 20 (blocked) and 30 (stale) are answers. A crash with one of these
    codes prints no plan, or one with another verdict, and stays a failure.
    """
    from bay_cli.plan import VERDICT_EXIT

    if not isinstance(document, dict) or not isinstance(document.get("plan_id"), str):
        return False
    verdict = document.get("verdict")
    return isinstance(verdict, str) and VERDICT_EXIT.get(verdict) == exit_code


def _seconds_between(start: str, end: str) -> float:
    try:
        delta = datetime.fromisoformat(end) - datetime.fromisoformat(start)
    except (TypeError, ValueError):
        return 0.0
    return round(max(0.0, delta.total_seconds()), 1)


def _snapshot(
    files: OpFiles,
    *,
    after_line: int | None = None,
    max_lines: int = _TAIL_LINES,
    details: bool = True,
    note: str | None = None,
) -> OperationSnapshot:
    """Read an operation from its files. ``details=False`` leaves out log and result."""
    state, done = _state(files)  # first: the log is complete once the exit record is there
    spec = read_json(files.cmd) or {}
    meta = read_json(files.meta) or {}
    mutating = bool(spec.get("mutating", True))
    started_at = str(spec.get("created_at") or meta.get("started_at") or "")
    finished_at = done.get("finished_at")
    error = done.get("error")
    status: OperationStatus = "running" if state == "running" else "crashed"
    if state == "finished":
        status = done.get("status", "failed")
    elif state == "crashed":
        error = "the runner stopped without a result, so nobody knows how far bay got"
        done = {"box_touched": None if mutating else False}

    kind = str(spec.get("kind", "unknown"))
    is_plan = kind in PLAN_KINDS and not mutating
    result: Any = None
    # The list needs the verdict of a plan too, or it would call it a failure.
    if state == "finished" and spec.get("expect_json") and (details or is_plan):
        with contextlib.suppress(OSError, ValueError):
            result = json.loads(files.stdout.read_text(encoding="utf-8"))
    if is_plan and status == "failed" and _is_plan_verdict(result, done.get("exit_code")):
        status, error = "succeeded", None
    if not details:
        result = None
    log = None
    if details:
        max_chars = _LOG_CHARS if result is None else _LOG_CHARS_WITH_RESULT
        log = read_log(files.log, after_line, max_lines, max_chars)

    fleet_dir = spec.get("fleet_dir")
    return OperationSnapshot(
        operation_id=files.operation_id,
        kind=kind,
        status=status,
        mutating=mutating,
        started_at=started_at,
        elapsed_seconds=_seconds_between(started_at, finished_at or now_iso()),
        fleet=fleet_display_name(Path(fleet_dir)) if fleet_dir else None,
        exit_code=done.get("exit_code"),
        box_touched=done.get("box_touched"),
        infra_roles=done.get("infra_roles"),
        receipt_unpushed=bool(done.get("receipt_unpushed")),
        finished_at=finished_at,
        cancel_requested="cancel_requested_at" in meta,
        error=error,
        note=note,
        result=result,
        log=log,
        metadata=spec.get("metadata"),
    )


# ── the manager ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Started:
    """A runner that this server started. Kept only to reap it and for the shutdown."""

    files: OpFiles
    process: subprocess.Popen[bytes]
    mutating: bool


class OperationManager:
    """Starts, watches and stops operations. Safe to share between threads."""

    def __init__(
        self,
        *,
        command: Sequence[str] = BAY_COMMAND,
        max_kept: int = MAX_KEPT_OPERATIONS,
        max_kept_bytes: int = MAX_KEPT_BYTES,
        cancel_grace_seconds: float = CANCEL_GRACE_SECONDS,
        interrupt_grace_seconds: float = INTERRUPT_GRACE_SECONDS,
    ) -> None:
        self._command = tuple(command)
        self._max_kept = max_kept
        self._max_kept_bytes = max_kept_bytes
        self._cancel_grace = cancel_grace_seconds
        self._interrupt_grace = interrupt_grace_seconds
        self._lock = threading.Lock()
        self._started: dict[str, _Started] = {}
        self._used: set[Path] = set()
        self._temp_dir: Path | None = None

    # ── start ───────────────────────────────────────────────────────────────

    def start(
        self,
        op_kind: str,
        argv: Sequence[str],
        *,
        fleet_dir: Path | None,
        mutating: bool,
        ctx: ToolContext,
        expect_json: bool = True,
        wait_seconds: float = DEFAULT_WAIT_SECONDS,
        metadata: Mapping[str, Any] | None = None,
    ) -> OperationSnapshot:
        """Run ``bay <argv>`` detached and wait up to ``wait_seconds`` for its end.

        ``argv`` starts with the verb; build it with :func:`bay_cli.mcp.runner.bay_args`.
        The fleet and the log are not part of it: the fleet is ``fleet_dir``, and the
        runner reads both output streams itself, so ``--log`` would write past the
        scrubber. Use ``expect_json=False`` for a command without ``--json``; its stdout
        goes to the log.

        A cancelled call only ends the waiting. The operation goes on, and
        :meth:`cancel` stops it.
        """
        check_bay_args(argv)
        if any(arg.partition("=")[0] == "--log" for arg in argv):
            raise McpToolError(VALIDATION_ERROR, "do not pass --log: the runner keeps the log")
        root = None if fleet_dir is None else fleet_dir.resolve()
        directory = self._open_directory(root)
        self._reap()
        self._prune(directory)
        files = OpFiles(directory, new_operation_id())
        spec = {
            "operation_id": files.operation_id,
            "kind": op_kind,
            "argv": bay_argv(argv, root, command=self._command),
            "cwd": None if root is None else str(root),
            "fleet_dir": None if root is None else str(root),
            "mutating": mutating,
            "expect_json": expect_json,
            "interrupt_grace_seconds": self._interrupt_grace,
            "metadata": to_jsonable(dict(metadata or {})),
            "created_at": now_iso(),
        }
        with self._start_slot(directory, root, mutating=mutating):
            ctx.raise_if_cancelled()
            self._launch(files, spec, ctx)

        progress = _ProgressReporter(files.log, ctx)
        seconds = min(MAX_WAIT_SECONDS, max(0.0, wait_seconds))
        _wait_for_end(files, seconds, ctx.cancel_event, progress.poll)
        progress.poll()
        return _snapshot(files)

    def _open_directory(self, root: Path | None) -> Path:
        try:
            if root is not None:
                _ignore_cache(root)
                directory = fleet_ops_dir(root)
                _make_private(directory)
            else:
                directory = self._open_shared_directory()
        except OSError as exc:
            raise McpToolError(INTERNAL_ERROR, f"cannot store operations: {exc}") from exc
        with self._lock:
            self._used.add(directory)
        return directory

    def _open_shared_directory(self) -> Path:
        directory = _runtime_ops_dir()
        if directory is not None:
            with contextlib.suppress(OSError):
                _make_private(directory.parent)
                _make_private(directory)
                return directory
        with self._lock:
            if self._temp_dir is None:
                self._temp_dir = Path(tempfile.mkdtemp(prefix="bay-mcp-ops-"))
            return self._temp_dir

    def _prune(self, directory: Path) -> None:
        """Delete old operations. The newest one stays, whatever its size.

        No lock is needed: an operation that is not running never runs again.
        """
        kept = size = 0
        for files in _operations(directory):
            if _is_running(files):
                continue
            kept += 1
            for path in _files_of(files):
                with contextlib.suppress(OSError):
                    size += path.stat().st_size
            if kept > 1 and (kept > self._max_kept or size > self._max_kept_bytes):
                _remove(files)

    @contextlib.contextmanager
    def _start_slot(
        self, directory: Path, root: Path | None, *, mutating: bool
    ) -> Iterator[None]:
        """Let one change and a few reads per fleet run, also when several servers start
        some at once.

        The slot is held until the new runner has its lock. From then on that lock makes
        the next check here count it. Reads and changes do not wait for each other.
        """
        name = ".start.lock" if mutating else ".start-read.lock"
        slot = take_lock(directory / name, seconds=_START_SECONDS)
        if slot is None:
            raise McpToolError(
                POLICY_REFUSED,
                "another server is starting an operation on this fleet",
                hint="Try again in a moment.",
                data={"reason": "fleet_busy"},
            )
        try:
            if mutating:
                self._refuse_when_busy(directory, root)
            else:
                self._refuse_too_many_reads(directory)
            yield
        finally:
            fcntl.flock(slot, fcntl.LOCK_UN)
            os.close(slot)

    @staticmethod
    def _refuse_too_many_reads(directory: Path) -> None:
        """Counts files and not what this server started: operations outlive their server."""
        running = [
            files.operation_id
            for files in _operations(directory)
            if (read_json(files.cmd) or {}).get("mutating") is False and _is_running(files)
        ]
        if len(running) >= MAX_RUNNING_READS:
            raise McpToolError(
                POLICY_REFUSED,
                f"busy: {len(running)} read-only operations already run on this fleet",
                hint="Wait for one with bay_op_status, or stop one with bay_op_cancel.",
                data={"reason": "fleet_busy", "operation_ids": running},
            )

    @staticmethod
    def _refuse_when_busy(directory: Path, root: Path | None) -> None:
        for files in _operations(directory):
            spec = read_json(files.cmd) or {}
            if spec.get("mutating", True) and _is_running(files):
                raise McpToolError(
                    POLICY_REFUSED,
                    f"operation {files.operation_id} ({spec.get('kind')}) still runs on this fleet",
                    hint="Wait for it with bay_op_status, then try again.",
                    data={"reason": "fleet_busy", "operation_id": files.operation_id},
                )
        if root is None:
            return
        from bay_cli import fleetsync

        try:
            holder = fleetsync.lock_holder(root)
        except (BayError, OSError) as exc:
            raise McpToolError(
                POLICY_REFUSED,
                f"cannot tell whether another bay run holds this fleet: {exc}",
                data={"reason": "git_failed"},
            ) from exc
        if holder is not None:
            raise McpToolError(
                POLICY_REFUSED,
                fleetsync.busy_message(holder),
                hint="Someone runs bay on this fleet outside this server. Wait, then try again.",
                data={"reason": "fleet_busy"},
            )

    def _launch(self, files: OpFiles, spec: Mapping[str, Any], ctx: ToolContext) -> None:
        """Start the runner and wait until it holds its lock. Raises when it does not."""
        write_json(files.cmd, spec)
        argv = [
            *(sys.executable, "-P", "-m", "bay_cli.mcp.runner"),
            *("--op-dir", str(files.directory), "--op-id", files.operation_id),
        ]
        detail = "it did not answer in time"
        # The runner writes there only when it cannot start, for example a broken import.
        with tempfile.TemporaryFile() as errors:
            try:
                process = subprocess.Popen(
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=errors,
                    cwd=spec["cwd"],
                    env=child_env(),
                    close_fds=True,
                    start_new_session=True,
                )
            except OSError as exc:
                _remove(files)
                raise McpToolError(INTERNAL_ERROR, f"cannot start bay: {exc.strerror}") from exc
            deadline = time.monotonic() + _START_SECONDS
            while time.monotonic() < deadline:
                ended = process.poll() is not None
                if files.meta.exists():
                    with self._lock:
                        self._started[files.operation_id] = _Started(
                            files, process, bool(spec["mutating"])
                        )
                    return
                if ended:
                    errors.seek(0)
                    detail = errors.read()[-2000:].decode("utf-8", errors="replace")
                    break
                time.sleep(0.01)
            process.kill()
            process.wait()
        _remove(files)
        raise McpToolError(
            INTERNAL_ERROR,
            "the operation runner did not start, so nothing was run",
            data={"detail": ctx.scrubber.scrub_text(detail)},
        )

    # ── look ────────────────────────────────────────────────────────────────

    @overload
    def get_status(
        self,
        operation_id: str,
        *,
        wait_seconds: float = 0,
        after_line: int = 0,
        max_lines: int = 100,
        ctx: ToolContext | None = None,
        fleet_dir: Path | None = None,
    ) -> OperationSnapshot: ...

    @overload
    def get_status(
        self,
        operation_id: None = None,
        *,
        wait_seconds: float = 0,
        after_line: int = 0,
        max_lines: int = 100,
        ctx: ToolContext | None = None,
        fleet_dir: Path | None = None,
    ) -> list[OperationSnapshot]: ...

    def get_status(
        self,
        operation_id: str | None = None,
        *,
        wait_seconds: float = 0,
        after_line: int = 0,
        max_lines: int = 100,
        ctx: ToolContext | None = None,
        fleet_dir: Path | None = None,
    ) -> OperationSnapshot | list[OperationSnapshot]:
        """One operation with a page of its log, or the newest ones without an id.

        With ``wait_seconds`` it first waits for the end of the operation. The list has
        neither logs nor results.
        """
        self._reap()
        if operation_id is None:
            return self._list(ctx, fleet_dir)
        files = self._find(operation_id, ctx, fleet_dir)
        seconds = min(MAX_WAIT_SECONDS, max(0.0, wait_seconds))
        _wait_for_end(files, seconds, ctx.cancel_event if ctx else None)
        return _snapshot(
            files,
            after_line=max(0, after_line),
            max_lines=min(MAX_LOG_LINES, max(1, max_lines)),
        )

    def _list(self, ctx: ToolContext | None, fleet_dir: Path | None) -> list[OperationSnapshot]:
        found = [f for d in self._search_path(ctx, fleet_dir) for f in _operations(d)]
        found.sort(key=lambda files: files.operation_id, reverse=True)
        return [_snapshot(files, details=False) for files in found[:_MAX_LISTED]]

    def _search_path(self, ctx: ToolContext | None, fleet_dir: Path | None) -> set[Path]:
        """The folders a caller may see. A pinned server never looks into another fleet."""
        if fleet_dir is not None:
            return {fleet_ops_dir(fleet_dir)}
        with self._lock:
            directories = set(self._used)
        shared = _runtime_ops_dir()
        if shared is not None:
            directories.add(shared)
        if ctx is not None:
            pinned = ctx.config.startup_fleet_dir
            fleets = registered_fleets().values() if pinned is None else [pinned]
            directories.update(map(fleet_ops_dir, fleets))
        return directories

    def _find(self, operation_id: str, ctx: ToolContext | None, fleet_dir: Path | None) -> OpFiles:
        if not is_operation_id(operation_id):
            raise McpToolError(
                VALIDATION_ERROR,
                "invalid operation_id",
                hint="Use the operation_id from a tool result, or omit it for a list.",
                data={"field": "operation_id"},
            )
        for directory in self._search_path(ctx, fleet_dir):
            files = OpFiles(directory, operation_id)
            if files.cmd.is_file():
                return files
        raise McpToolError(
            NOT_FOUND,
            f"no operation {operation_id}",
            hint="Call bay_op_status without operation_id for a list. Old ones are deleted.",
        )

    # ── stop ────────────────────────────────────────────────────────────────

    def cancel(
        self,
        operation_id: str,
        *,
        force: bool = False,
        ctx: ToolContext | None = None,
        fleet_dir: Path | None = None,
    ) -> OperationSnapshot:
        """Stop an operation the way Ctrl-C does, so ``bay`` can put the fleet back.

        That can take longer than this call waits. The runner sends SIGTERM by itself
        when ``interrupt_grace_seconds`` are over. ``force`` does not wait for that: it
        sends SIGTERM after ``cancel_grace_seconds``, or at once when a cancel was
        already requested, and then SIGKILL.
        """
        files = self._find(operation_id, ctx, fleet_dir)
        event = ctx.cancel_event if ctx else None
        if not _is_running(files):
            return _snapshot(files, note="it had already ended, so nothing was stopped")

        requested = "cancel_requested_at" in (read_json(files.meta) or {})
        if not requested and not _signal_runner(files, signal.SIGINT) and _is_running(files):
            raise McpToolError(POLICY_REFUSED, "the operation is still starting; try again")
        if not (requested and force):
            _wait_for_end(files, self._cancel_grace, event)
        if force:
            # The runner answers the first SIGTERM with SIGTERM, the second with SIGKILL.
            for _ in range(2):
                if _is_running(files) and _signal_runner(files, signal.SIGTERM):
                    _wait_for_end(files, self._cancel_grace, event)
        note = None
        if _is_running(files):
            note = (
                "bay got the cancel and is still cleaning up. Ask bay_op_status. "
                "force=true ends it now, but can leave the fleet half restored and the "
                "box locked for deploys."
            )
        return _snapshot(files, note=note)

    def on_server_shutdown(self) -> None:
        """Stop the read-only operations of this server. A change to a box goes on."""
        self._reap()
        with self._lock:
            started = list(self._started.values())
        for operation in started:
            if not operation.mutating:
                _signal_runner(operation.files, signal.SIGTERM)

    def _reap(self) -> None:
        """Forget runners that ended, so they do not stay as zombies."""
        with self._lock:
            for op_id, operation in list(self._started.items()):
                if operation.process.poll() is not None:
                    del self._started[op_id]


# ── the one manager of this process ─────────────────────────────────────────

_manager: OperationManager | None = None
_manager_lock = threading.Lock()


def get_operation_manager() -> OperationManager:
    """The manager that all tools of this server share."""
    global _manager
    with _manager_lock:
        if _manager is None:
            _manager = OperationManager()
        return _manager


def set_operation_manager(manager: OperationManager | None) -> None:
    """Replace the shared manager. For tests; None makes the next call build a new one."""
    global _manager
    with _manager_lock:
        _manager = manager


@atexit.register
def _shut_down() -> None:
    if _manager is not None:
        _manager.on_server_shutdown()
