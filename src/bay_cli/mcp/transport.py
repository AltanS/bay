"""Stdio for ``bay mcp``: file descriptor isolation and newline-delimited framing.

The protocol owns stdin and stdout, and any library or child process can touch both. A
stray ``print`` corrupts a frame, and an ``ssh`` child that inherits FD 0 eats requests.
:class:`StdioIsolation` moves the two pipes to private descriptors and leaves
``/dev/null`` and a log file in their place.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import threading
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any, BinaryIO, Final, Self, TextIO, cast

from bay_cli.errors import BayError

#: One request is a few KB. The limit stops a client from filling the memory.
MAX_MESSAGE_CHARS: Final = 10 * 1024 * 1024


class StdioIsolation:
    """Give the protocol private copies of FD 0 and FD 1 until the block ends.

    Only ``bay mcp`` uses this. It changes the whole process, so tests that run the
    server in memory pass their own streams to :class:`StdioTransport` instead.

    FD 1 goes to a ``0600`` file and not to stderr: a client that never reads stderr
    lets that pipe fill up, and the next write would block the server for good.
    Without ``log_file`` it is a file with no name, so nothing stays on the disk even
    when the client kills the server.
    """

    def __init__(self, log_file: Path | None = None) -> None:
        self._requested_log = log_file
        self._undo: list[tuple[Any, ...]] = []
        self.log_stream: TextIO
        self.proto_in: BinaryIO
        self.proto_out: BinaryIO

    def __enter__(self) -> Self:
        if self._undo:
            raise RuntimeError("StdioIsolation is already active")
        try:
            self._isolate()
        except BaseException:
            self._restore()
            raise
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._restore()

    def _open_log(self) -> int:
        if self._requested_log is None:
            fd, name = tempfile.mkstemp(prefix="bay-mcp-", suffix=".log")
            os.unlink(name)
            return fd
        path = self._requested_log.expanduser()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC, 0o600)
        except OSError as exc:
            raise BayError(f"cannot open the log file {path}: {exc.strerror}") from exc
        if stat.S_ISREG(os.fstat(fd).st_mode):
            os.fchmod(fd, 0o600)  # the file may be older, with a wider mode
        return fd

    def _isolate(self) -> None:
        stdout = sys.stdout
        with contextlib.suppress(ValueError, OSError):
            stdout.flush()

        log_fd = self._open_log()
        self.log_stream = open(
            log_fd, "w", encoding="utf-8", errors="backslashreplace", buffering=1
        )
        self._undo.append((_close_quietly, self.log_stream))

        in_fd = self._private_copy(0)
        out_fd = self._private_copy(1)
        # Unbuffered, so a broken pipe leaves no bytes behind that a later close would
        # try to send again. The descriptors belong to this object, not to the streams:
        # closing a stream would wait for a reader thread that is still in `readline`.
        self.proto_in = cast(BinaryIO, open(in_fd, "rb", closefd=False))
        self.proto_out = cast(BinaryIO, open(out_fd, "wb", buffering=0, closefd=False))

        null_fd = os.open(os.devnull, os.O_RDONLY | os.O_CLOEXEC)
        try:
            self._undo.append((os.dup2, in_fd, 0, os.get_inheritable(0)))
            os.dup2(null_fd, 0)
        finally:
            os.close(null_fd)
        self._undo.append((os.dup2, out_fd, 1, os.get_inheritable(1)))
        os.dup2(log_fd, 1)

        # The old stream still writes to FD 1. What it holds must reach the log, so this
        # flush is undone (runs) before FD 1 is the protocol pipe again.
        self._undo.append((_flush_quietly, stdout))
        self._undo.append((setattr, sys, "stdout", stdout))
        sys.stdout = self.log_stream

    def _private_copy(self, fd: int) -> int:
        copy = os.dup(fd)
        os.set_inheritable(copy, False)
        self._undo.append((os.close, copy))
        # A non-blocking pipe would make reads and writes return early.
        self._undo.append((os.set_blocking, copy, os.get_blocking(copy)))
        os.set_blocking(copy, True)
        return copy

    def _restore(self) -> None:
        """Undo every step that happened, newest first, even when one of them fails."""
        while self._undo:
            action, *args = self._undo.pop()
            with contextlib.suppress(OSError):
                action(*args)


def _flush_quietly(stream: TextIO) -> None:
    with contextlib.suppress(ValueError, OSError):
        stream.flush()


def _close_quietly(stream: TextIO) -> None:
    with contextlib.suppress(ValueError, OSError):
        stream.close()


@dataclass(frozen=True)
class Incoming:
    """One line from the client: the parsed value, or why it could not be parsed."""

    payload: Any = None
    error: str | None = None


def encode_message(message: Mapping[str, Any]) -> bytes:
    """One JSON-RPC message as one line. Raises ``ValueError`` on NaN and infinity."""
    text = json.dumps(message, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    return text.encode("ascii") + b"\n"


class StdioTransport:
    """Newline-delimited JSON over two streams. ``send`` is safe from any thread."""

    def __init__(self, stdin: BinaryIO | TextIO, stdout: BinaryIO | TextIO) -> None:
        self._in = stdin
        self._out = stdout
        self._text_out = isinstance(stdout, io.TextIOBase)
        self._lock = threading.Lock()
        self._closed = threading.Event()

    @property
    def closed(self) -> bool:
        """True after a write failed because the client went away."""
        return self._closed.is_set()

    def incoming(self) -> Iterator[Incoming]:
        """Every message until EOF. A bad line is reported and the stream goes on."""
        while True:
            try:
                line = self._in.readline(MAX_MESSAGE_CHARS + 1)
            except (OSError, ValueError):
                return
            if not line:
                return
            if len(line) > MAX_MESSAGE_CHARS:
                self._skip_rest_of(line)
                yield Incoming(error=f"message is longer than {MAX_MESSAGE_CHARS} bytes")
                continue
            if not line.strip():
                continue
            try:
                yield Incoming(payload=json.loads(line))
            except (ValueError, RecursionError) as exc:  # includes bad UTF-8
                yield Incoming(error=f"parse error: {exc}")

    def _skip_rest_of(self, line: bytes | str) -> None:
        newline: Any = b"\n" if isinstance(line, bytes) else "\n"
        while line and not line.endswith(newline):
            line = self._in.readline(MAX_MESSAGE_CHARS)

    def send(self, message: Mapping[str, Any]) -> bool:
        """Write one message. False when the client is gone, which is not an error."""
        data = encode_message(message)
        with self._lock:
            if self.closed:
                return False
            try:
                self._write(data)
            except (OSError, ValueError):  # broken pipe, or a stream that was closed
                self._closed.set()
                return False
        return True

    def _write(self, data: bytes) -> None:
        if self._text_out:
            cast(TextIO, self._out).write(data.decode("ascii"))
        else:
            view = memoryview(data)
            while view:
                view = view[cast(BinaryIO, self._out).write(view) :]
        self._out.flush()

    def send_notification(self, method: str, params: Mapping[str, Any]) -> bool:
        """A message without an id: progress, or a log line."""
        return self.send({"jsonrpc": "2.0", "method": method, "params": dict(params)})
