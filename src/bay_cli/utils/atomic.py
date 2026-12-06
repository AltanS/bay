"""Atomic file writes: unique temp file + fsync + os.replace."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


def atomic_write_text(
    path: Path,
    text: str,
    *,
    mode: int | None = None,
    encoding: str = "utf-8",
) -> Path:
    """Write ``text`` to ``path`` atomically via ``mkstemp`` + ``fsync`` + ``os.replace``.

    Creates missing parent directories, writes to a unique temp file in the
    target directory (so concurrent writers never collide on a shared ``.tmp``
    name), flushes and fsyncs before replacing ``path``, and cleans up the temp
    file on any failure.

    When ``mode`` is None, preserves the existing file's permissions if
    ``path`` already exists, otherwise sets ``0o644``.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        try:
            mode = path.stat().st_mode & 0o777
        except OSError:
            mode = 0o644
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding=encoding) as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path
