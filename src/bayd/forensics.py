"""Crash forensics capture, log redaction, and auto-rollback policy evaluation."""
from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

from bay_spec.models import PolicySpec

from .state import atomic_write_json

_BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

# Patterns for redacting secrets and PII in logs & forensic tails
_SECRET_KV_RE = re.compile(
    r"(?i)\b([A-Z0-9_]*(?:SECRET|TOKEN|PASSWORD|PASSWD|API_KEY|PRIVATE_KEY|ACCESS_KEY|AUTH)"
    r"[A-Z0-9_]*)\s*([=:])\s*([^\s\"'`,;]+)"
)
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]+")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]+-----[\s\S]*?-----END [A-Z0-9 ]+-----",
    re.MULTILINE,
)


def scrub_logs(
    text: str,
    *,
    extra_secrets: Sequence[str] = (),
    redact_emails: bool = True,
) -> str:
    """Scrub secret key/value pairs, bearer tokens, PEM blocks, and optional emails."""
    out = _PEM_RE.sub("[REDACTED_PEM_BLOCK]", text)
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    out = _SECRET_KV_RE.sub(r"\1\2[REDACTED]", out)
    if redact_emails:
        out = _EMAIL_RE.sub("[REDACTED_EMAIL]", out)
    for secret in extra_secrets:
        if secret and len(secret) >= 4:
            out = out.replace(secret, "[REDACTED]")
    return out


@dataclass(frozen=True)
class ForensicBundle:
    """Structured diagnostic snapshot captured when a container action fails."""

    bundle_id: str
    captured_at: str
    container_name: str
    reason: str
    manifest_commit: str
    status: str | None = None
    exit_code: int | None = None
    oom_killed: bool = False
    restart_count: int = 0
    health: str | None = None
    image: str | None = None
    config_hash: str | None = None
    log_tail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "bundle_id": self.bundle_id,
            "captured_at": self.captured_at,
            "container_name": self.container_name,
            "reason": self.reason,
            "manifest_commit": self.manifest_commit,
            "status": self.status,
            "exit_code": self.exit_code,
            "oom_killed": self.oom_killed,
            "restart_count": self.restart_count,
            "health": self.health,
            "image": self.image,
            "config_hash": self.config_hash,
            "log_tail": self.log_tail,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        raw_exit = data.get("exit_code")
        exit_code = (
            int(raw_exit)
            if isinstance(raw_exit, int) and not isinstance(raw_exit, bool)
            else None
        )
        return cls(
            bundle_id=str(data["bundle_id"]),
            captured_at=str(data.get("captured_at") or ""),
            container_name=str(data["container_name"]),
            reason=str(data.get("reason") or ""),
            manifest_commit=str(data.get("manifest_commit") or ""),
            status=str(data["status"]) if data.get("status") is not None else None,
            exit_code=exit_code,
            oom_killed=bool(data.get("oom_killed", False)),
            restart_count=int(data.get("restart_count", 0)),
            health=str(data["health"]) if data.get("health") is not None else None,
            image=str(data["image"]) if data.get("image") is not None else None,
            config_hash=(
                str(data["config_hash"]) if data.get("config_hash") is not None else None
            ),
            log_tail=str(data.get("log_tail") or ""),
        )


def _extract_raw_diagnostics(client: Any, container_name: str) -> tuple[int | None, bool]:
    """Best-effort read of ExitCode and OOMKilled from optional raw inspection hooks."""
    inspect_raw = getattr(client, "inspect_raw", None)
    if callable(inspect_raw):
        try:
            attrs = inspect_raw(container_name)
            if isinstance(attrs, Mapping):
                st = attrs.get("State")
                if isinstance(st, Mapping):
                    raw_code = st.get("ExitCode")
                    exit_code = (
                        int(raw_code)
                        if isinstance(raw_code, int) and not isinstance(raw_code, bool)
                        else None
                    )
                    oom = bool(st.get("OOMKilled", False))
                    return exit_code, oom
        except Exception:  # noqa: BLE001 - diagnostic read must never raise
            return None, False
    return None, False


def _extract_logs(client: Any, container_name: str, log_lines: int) -> str:
    logs_fn = getattr(client, "logs", None)
    if callable(logs_fn):
        try:
            raw = logs_fn(container_name, tail=log_lines)
            if isinstance(raw, bytes):
                return raw.decode("utf-8", errors="replace")
            return str(raw)
        except Exception:  # noqa: BLE001 - diagnostic read must never raise
            return ""
    return ""


def capture_forensics(
    client: Any,
    container_name: str,
    reason: str,
    manifest_commit: str,
    *,
    log_lines: int = 200,
    forensics_dir: Path | None = None,
    scrub: bool = True,
    extra_secrets: Sequence[str] = (),
) -> ForensicBundle:
    """Capture container diagnostics + log tail and persist atomically when configured."""
    now = datetime.now(UTC)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", container_name).strip("_") or "container"
    bundle_id = f"{stamp}-{safe_name}-{uuid.uuid4().hex[:8]}"

    status: str | None = None
    restart_count = 0
    health: str | None = None
    image: str | None = None
    config_hash: str | None = None

    try:
        state = client.inspect(container_name)
        if getattr(state, "exists", False):
            status = state.status
            restart_count = int(getattr(state, "restart_count", 0) or 0)
            health = state.health
            image = state.image
            config_hash = state.config_hash
    except Exception:  # noqa: BLE001 - never lose forensics due to inspect error
        pass

    exit_code, oom_killed = _extract_raw_diagnostics(client, container_name)
    raw_tail = _extract_logs(client, container_name, log_lines)
    if raw_tail:
        lines = raw_tail.splitlines()[-log_lines:]
        raw_tail = "\n".join(lines)
    log_tail = (
        scrub_logs(raw_tail, extra_secrets=extra_secrets) if scrub and raw_tail else raw_tail
    )

    bundle = ForensicBundle(
        bundle_id=bundle_id,
        captured_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        container_name=container_name,
        reason=reason,
        manifest_commit=manifest_commit,
        status=status,
        exit_code=exit_code,
        oom_killed=oom_killed,
        restart_count=restart_count,
        health=health,
        image=image,
        config_hash=config_hash,
        log_tail=log_tail,
    )

    if forensics_dir is not None:
        target = forensics_dir / f"{bundle.bundle_id}.json"
        atomic_write_json(target, bundle.to_dict(), mode=0o600)

    return bundle


def list_forensics(forensics_dir: Path, *, limit: int = 50) -> list[dict[str, Any]]:
    """Return metadata summaries of persisted forensic bundles, newest first."""
    if not forensics_dir.is_dir():
        return []
    files = sorted(forensics_dir.glob("*.json"), reverse=True)
    out: list[dict[str, Any]] = []
    for path in files[:limit]:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, Mapping):
                out.append(
                    {
                        "bundle_id": str(raw.get("bundle_id") or path.stem),
                        "captured_at": str(raw.get("captured_at") or ""),
                        "container_name": str(raw.get("container_name") or ""),
                        "reason": str(raw.get("reason") or ""),
                        "manifest_commit": str(raw.get("manifest_commit") or ""),
                        "status": raw.get("status"),
                        "exit_code": raw.get("exit_code"),
                        "oom_killed": bool(raw.get("oom_killed", False)),
                    }
                )
        except (OSError, ValueError):
            continue
    return out


def load_forensic(forensics_dir: Path, bundle_id: str) -> ForensicBundle | None:
    """Load one persisted :class:`ForensicBundle` by ID, guarding against path traversal."""
    if not bundle_id or not _BUNDLE_ID_RE.match(bundle_id) or ".." in bundle_id:
        raise ValueError(f"invalid forensic bundle id: {bundle_id!r}")
    path = forensics_dir / f"{bundle_id}.json"
    if not path.is_file():
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        return None
    return ForensicBundle.from_dict(raw)


def should_auto_rollback(
    policy: PolicySpec,
    *,
    failed_count: int,
    total_changes: int,
    forensic_bundles: Sequence[ForensicBundle] = (),
) -> tuple[bool, str]:
    """Decide whether automatic rollback is allowed and warranted under ``policy``."""
    if failed_count <= 0:
        return False, "no failed actions"
    if not policy.allow_agent_rollback:
        return False, "automatic rollback disabled by policy"
    if total_changes > policy.max_auto_blast_radius:
        return (
            False,
            f"blast radius {total_changes} exceeds max_auto_blast_radius "
            f"({policy.max_auto_blast_radius}); human review required",
        )
    if any(b.oom_killed for b in forensic_bundles):
        return True, "OOMKilled detected during apply within allowed blast radius"
    if any(b.exit_code is not None and b.exit_code != 0 for b in forensic_bundles):
        return True, "non-zero container exit detected within allowed blast radius"
    return True, f"{failed_count} failed action(s) within allowed blast radius"
