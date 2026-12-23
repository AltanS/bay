"""Atomic, flock-serialized host daemon state persistence."""
from __future__ import annotations

import fcntl
import json
import os
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self

_MAX_HISTORY = 50
_MAX_DELIVERIES = 500
_LOCK_POLL_SECONDS = 0.05


class HostShuttingDown(RuntimeError):
    """bayd is stopping, so it starts no new change on this host."""

    def __init__(self) -> None:
        super().__init__("bayd is stopping and takes no new changes; try again after the restart")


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


#: Manifest keys that change when the same desired state is compiled again.
_VOLATILE_MANIFEST_KEYS = frozenset({"manifest_id", "compiled_at", "signature", "signer_key_id"})


def manifest_content(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """The part of a stored manifest that says what the host must run.

    A sealed env payload is left out too: sealing uses random bytes, so it differs on
    each compile. The ``sha256`` next to it covers the env values.
    """
    out = {k: v for k, v in manifest.items() if k not in _VOLATILE_MANIFEST_KEYS}
    env_files = manifest.get("env_files")
    if isinstance(env_files, list):
        out["env_files"] = [
            {k: v for k, v in entry.items() if k != "encrypted_box_payload"}
            if isinstance(entry, Mapping)
            else entry
            for entry in env_files
        ]
    return out


@dataclass
class BaydState:
    """Persistent state of ``bayd`` on one host."""

    current_manifest: dict[str, Any] | None = None
    #: The last manifest before ``current_manifest`` that was applied with success and
    #: has other content. ``/v1/rollback`` applies it.
    previous_manifest: dict[str, Any] | None = None
    #: False when the last apply of ``current_manifest`` failed.
    current_ok: bool = True
    applied_history: list[dict[str, Any]] = field(default_factory=list)
    adoption_report: dict[str, Any] | None = None
    circuit_breakers: dict[str, dict[str, Any]] = field(default_factory=dict)
    active_build_epochs: dict[str, dict[str, Any]] = field(default_factory=dict)
    seen_deliveries: list[str] = field(default_factory=list)
    traefik_config: dict[str, Any] = field(default_factory=dict)

    def record_applied(self, manifest: dict[str, Any], *, ok: bool) -> None:
        """Make ``manifest`` the current one and keep the last good one for rollback.

        A failed manifest never becomes the rollback target, and a repeat of the same
        content does not push the older target out.
        """
        outgoing = self.current_manifest
        if (
            outgoing is not None
            and self.current_ok
            and manifest_content(outgoing) != manifest_content(manifest)
        ):
            self.previous_manifest = outgoing
        self.current_manifest = manifest
        self.current_ok = ok

    def to_dict(self) -> dict[str, Any]:
        return {
            "current_manifest": self.current_manifest,
            "previous_manifest": self.previous_manifest,
            "current_ok": self.current_ok,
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
            # A state file from before this key holds no verdict: true, as before.
            current_ok=data.get("current_ok") is not False,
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
        self._state_path = state_dir / "state.json"
        self._state_lock_path = state_dir / ".state.lock"
        self._host_lock_path = state_dir / ".host.lock"
        self._thread_lock = threading.RLock()
        self._host_thread_lock = threading.RLock()
        self._closing = threading.Event()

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
        """Serialize mutating host operations (apply, rollback, webhook swap).

        Never nest it: each call opens its own descriptor for ``flock``, so a second call
        in the same thread waits for the first one forever. Raises
        :class:`HostShuttingDown` after :meth:`begin_shutdown`, also for a caller that
        already waited in the queue at that moment.
        """
        with self._host_thread_lock, self._file_lock(self._host_lock_path):
            if self._closing.is_set():
                raise HostShuttingDown
            yield

    def begin_shutdown(self) -> None:
        """Let the change that holds the host lock finish, and start no other one."""
        self._closing.set()

    def wait_until_idle(self, timeout: float) -> bool:
        """Wait until no change holds the host lock. False when ``timeout`` seconds pass."""
        deadline = time.monotonic() + max(0.0, timeout)
        if not self._host_thread_lock.acquire(timeout=max(0.0, timeout)):
            return False
        try:
            self._host_lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self._host_lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        return True
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            return False
                        time.sleep(_LOCK_POLL_SECONDS)
            finally:
                os.close(fd)
        finally:
            self._host_thread_lock.release()

    def load(self) -> BaydState:
        """Load the current ``BaydState`` from disk (or return empty state if absent)."""
        with self._thread_lock, self._file_lock(self._state_lock_path):
            if not self._state_path.is_file():
                return BaydState()
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, Mapping):
                return BaydState()
            return BaydState.from_dict(raw)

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
