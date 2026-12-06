"""Atomic, flock-serialized host daemon state persistence."""
from __future__ import annotations

import fcntl
import json
import os
import tempfile
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self

_MAX_HISTORY = 50
_MAX_DELIVERIES = 500


def atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    """Write ``data`` to ``path`` atomically via ``mkstemp`` + ``fsync`` + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def atomic_write_json(path: Path, payload: Any, *, mode: int = 0o600) -> None:
    """Serialize ``payload`` to UTF-8 JSON and atomically replace ``path``."""
    raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    atomic_write_bytes(path, raw, mode=mode)


@dataclass
class BaydState:
    """Persistent state of ``bayd`` on one host."""

    current_manifest: dict[str, Any] | None = None
    previous_manifest: dict[str, Any] | None = None
    applied_history: list[dict[str, Any]] = field(default_factory=list)
    adoption_report: dict[str, Any] | None = None
    circuit_breakers: dict[str, dict[str, Any]] = field(default_factory=dict)
    active_build_epochs: dict[str, dict[str, Any]] = field(default_factory=dict)
    seen_deliveries: list[str] = field(default_factory=list)
    traefik_config: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "current_manifest": self.current_manifest,
            "previous_manifest": self.previous_manifest,
            "applied_history": list(self.applied_history[-_MAX_HISTORY:]),
            "adoption_report": self.adoption_report,
            "circuit_breakers": dict(self.circuit_breakers),
            "active_build_epochs": dict(self.active_build_epochs),
            "seen_deliveries": list(self.seen_deliveries[-_MAX_DELIVERIES:]),
            "traefik_config": dict(self.traefik_config),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        cur = data.get("current_manifest")
        prev = data.get("previous_manifest")
        hist = data.get("applied_history")
        adopt = data.get("adoption_report")
        cb = data.get("circuit_breakers")
        epochs = data.get("active_build_epochs")
        deliv = data.get("seen_deliveries")
        traefik = data.get("traefik_config")
        return cls(
            current_manifest=dict(cur) if isinstance(cur, Mapping) else None,
            previous_manifest=dict(prev) if isinstance(prev, Mapping) else None,
            applied_history=[dict(x) for x in hist if isinstance(x, Mapping)]
            if isinstance(hist, list)
            else [],
            adoption_report=dict(adopt) if isinstance(adopt, Mapping) else None,
            circuit_breakers={
                str(k): dict(v) for k, v in cb.items() if isinstance(v, Mapping)
            }
            if isinstance(cb, Mapping)
            else {},
            active_build_epochs={
                str(k): dict(v) for k, v in epochs.items() if isinstance(v, Mapping)
            }
            if isinstance(epochs, Mapping)
            else {},
            seen_deliveries=[str(d) for d in deliv] if isinstance(deliv, list) else [],
            traefik_config=dict(traefik) if isinstance(traefik, Mapping) else {},
        )


class StateStore:
    """Thread-safe and process-safe store for :class:`BaydState`."""

    def __init__(self, state_dir: Path) -> None:
        self._state_dir = state_dir
        self._state_path = state_dir / "state.json"
        self._state_lock_path = state_dir / ".state.lock"
        self._host_lock_path = state_dir / ".host.lock"
        self._thread_lock = threading.RLock()
        self._host_thread_lock = threading.RLock()

    @property
    def state_path(self) -> Path:
        return self._state_path

    @contextmanager
    def _file_lock(self, lock_path: Path) -> Iterator[None]:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    @contextmanager
    def host_lock(self) -> Iterator[None]:
        """Serialize mutating host operations (apply, rollback, webhook swap)."""
        with self._host_thread_lock, self._file_lock(self._host_lock_path):
            yield

    def load(self) -> BaydState:
        """Load the current ``BaydState`` from disk (or return empty state if absent)."""
        with self._thread_lock, self._file_lock(self._state_lock_path):
            if not self._state_path.is_file():
                return BaydState()
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, Mapping):
                return BaydState()
            return BaydState.from_dict(raw)

    def save(self, state: BaydState) -> None:
        """Persist ``state`` atomically under ``flock``."""
        with self._thread_lock, self._file_lock(self._state_lock_path):
            atomic_write_json(self._state_path, state.to_dict(), mode=0o600)

    @contextmanager
    def update(self) -> Iterator[BaydState]:
        """Atomically load, yield for in-place mutation, and persist ``BaydState``."""
        with self._thread_lock, self._file_lock(self._state_lock_path):
            if self._state_path.is_file():
                raw = json.loads(self._state_path.read_text(encoding="utf-8"))
                state = BaydState.from_dict(raw) if isinstance(raw, Mapping) else BaydState()
            else:
                state = BaydState()
            yield state
            atomic_write_json(self._state_path, state.to_dict(), mode=0o600)
