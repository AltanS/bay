"""Crash forensics capture, log redaction, and auto-rollback policy evaluation."""
from __future__ import annotations

import json
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any, Self
from urllib.parse import quote

from bay_spec.models import PolicySpec

from .state import atomic_write_json

_BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

# ── redaction of secrets and PII in logs, forensic tails and error text ──────
#
# bay_cli is not installed on the box, so this is a smaller copy of the rules in
# bay_cli/mcp/scrub.py. Repeats that can start at many places have an upper bound, so
# hostile log text cannot make a pattern slow.

REDACTED = "[REDACTED]"
#: Shorter known values are normal words ("prod", "8080"), and logs need those.
MIN_KNOWN_SECRET_CHARS = 6

#: Match anywhere inside a key name, with the separators removed.
_SENSITIVE_FRAGMENTS = (
    "secret",
    "token",
    "password",
    "passwd",
    "passphrase",
    "credential",
    "apikey",
    "privatekey",
    "accesskey",
    "encryptionkey",
    "auth",
)
#: Match only as a whole word: ``pass`` is also in "bypass".
_SENSITIVE_WORDS = frozenset({"pass", "pwd", "cookie", "cookies", "creds"})
#: ``<word>_key`` names that hold key material.
_KEY_PREFIXES = frozenset({"app", "cookie", "hmac", "jwt", "master", "session", "signing"})
_AUTHOR_RE = re.compile(r"author(?!iz)")  # "author" and "authority", not "authorization"
_CAMEL_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_WORD_SPLIT_RE = re.compile(r"[^a-z0-9]+")

_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]{1,64}-----[\s\S]{0,16384}?-----END [A-Z0-9 ]{1,64}-----"
)
_PEM_KEY = r"(?:[A-Z0-9]+ ){0,4}PRIVATE KEY(?: BLOCK)?-----"
#: A log tail can cut a private key: no END line, or no BEGIN line.
_PEM_HEAD_RE = re.compile(rf"-----BEGIN {_PEM_KEY}[\s\S]*\Z")
_PEM_TAIL_RE = re.compile(
    rf"(?m)^(?:[ \t]*[A-Za-z0-9+/=]+[ \t]*\r?\n){{0,128}}[ \t]*-----END {_PEM_KEY}"
)
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]+")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,255}\.[A-Za-z]{2,}\b")
#: ``scheme://user:password@``, user optional. Greedy to the last ``@`` of the word, so a
#: password with an ``@`` goes whole. ``host:8080/path@x`` is a port, not a password.
_URL_CREDENTIALS_RE = re.compile(
    r"(?i)(?<![a-z0-9])([a-z][a-z0-9+.-]{0,31}://[^\s/@:\"'<>\\]*:)"
    r"(?!\d{1,5}[/?#])[^\s\"'<>\\]{1,1024}@"
)

#: ``KEY=``, ``KEY: ``, ``"key": `` and the escaped ``\"key\": `` of JSON inside JSON.
_KEY_RE = re.compile(
    r"(?<![\w.-])-{0,2}(?P<key>[A-Za-z_][\w.-]{0,127})"
    r"(?P<close>\\*[\"'])?[ \t]*(?:=>|:=|={1,3}|:(?!:))[ \t]*"
)
_QUOTE_RE = re.compile(r"\\*[\"']")
_ENCLOSING_QUOTE_RE = re.compile(r"\\*[\"'`]\Z")
#: An opener with nothing after it: the value is on the next lines. It must stay, because
#: the MCP scrubber on the operator's machine reads it to find the end of the value.
_LONE_OPENER_RE = re.compile(r"(?:[\[{(]|[|>][0-9+-]{0,2})[ \t]*\r?(?=\n|\Z)")
_BLOCK_MARK_RE = re.compile(r"[|>][0-9+-]{0,2}(?=[ \t])")
_NOTHING_RE = re.compile(r"(?i)(?:null|none|nil|true|false|~|\"\"|'')(?=[\s,;)}\]]|\Z)")
#: One word. A backslash ends it only as an escape (``\n`` or ``\"`` inside JSON).
_WORD_RE = re.compile(r"(?:[^\s\"'`\\]|\\(?![\"'nrt]))+")
_QUERY_VALUE_RE = re.compile(r"[^\s\"'`\\&#]+")
_HEADER_KEYS = frozenset({"authorization", "proxy-authorization", "cookie", "set-cookie"})


def is_sensitive_key(name: str) -> bool:
    """True when a value stored under ``name`` must not go into a log or an answer."""
    words = [w for w in _WORD_SPLIT_RE.split(_CAMEL_RE.sub("_", name).lower()) if w]
    if not _SENSITIVE_WORDS.isdisjoint(words):
        return True
    joined = _AUTHOR_RE.sub("", "".join(words))
    if any(fragment in joined for fragment in _SENSITIVE_FRAGMENTS):
        return True
    return any(w == "key" and before in _KEY_PREFIXES for before, w in pairwise(words))


def _closing_quote(text: str, start: int, limit: int, mark: str) -> int:
    """Index of the ``mark`` that ends the string open at ``start``, or -1.

    ``mark`` is the quote with the backslashes that escape it. A quote with more
    backslashes belongs to the value.
    """
    depth = len(mark) - 1
    at = text.find(mark[-1], start, limit)
    while at >= 0:
        first = at
        while first > start and text[first - 1] == "\\":
            first -= 1
        slashes = at - first
        if slashes <= depth or (depth == 0 and slashes % 2 == 0):
            return at - min(slashes, depth)
        at = text.find(mark[-1], at + 1, limit)
    return -1


def _after_bracket(text: str, pos: int, limit: int) -> int:
    """Index after the bracket that closes the one at ``pos``, or -1. Skips strings."""
    depth = 0
    while pos < limit:
        mark = _QUOTE_RE.match(text, pos, limit)
        if mark is not None:
            end = _closing_quote(text, mark.end(), limit, mark[0])
            if end < 0:
                return -1
            pos = end + len(mark[0])
            continue
        if text[pos] in "{[":
            depth += 1
        elif text[pos] in "}]":
            depth -= 1
            if depth == 0:
                return pos + 1
        pos += 1
    return -1


def _quoted_value(text: str, mark: str, body: int, eol: int) -> tuple[str, int]:
    if text.startswith(mark * 2, body):  # three quotes: Python, TOML and dotenv
        triple = mark * 3
        end = text.find(triple, body + 2 * len(mark), eol)
        if end < 0:
            return triple + REDACTED, eol
        return triple + REDACTED + triple, end + len(triple)
    end = _closing_quote(text, body, eol, mark)
    if end < 0:
        return mark + REDACTED, eol
    if not text.startswith(mark, end):  # the string around this one ended first
        return mark + REDACTED, end
    return mark + REDACTED + mark, end + len(mark)


def _redacted_value(text: str, key: re.Match[str]) -> tuple[str, int]:
    """What replaces the value after ``key``, and where that value ends."""
    pos = key.end()
    eol = text.find("\n", pos)
    eol = len(text) if eol < 0 else eol
    if pos < eol and text[eol - 1] == "\r":
        eol -= 1
    if (
        pos >= eol
        or text.startswith(REDACTED, pos)
        or _NOTHING_RE.match(text, pos)
        or _LONE_OPENER_RE.match(text, pos)
    ):
        return "", pos
    mark = _QUOTE_RE.match(text, pos)
    if mark is not None:
        return _quoted_value(text, mark[0], mark.end(), eol)
    close = key["close"] or ""
    marker = close + REDACTED + close  # a quoted key means JSON
    if text[pos] in "{[":
        end = _after_bracket(text, pos, eol)
        # Not closed on this line: keep the opener, see _LONE_OPENER_RE.
        return (marker, end) if end >= 0 else (text[pos] + marker, eol)
    block = _BLOCK_MARK_RE.match(text, pos, eol)
    if block is not None:
        return f"{block[0]} {marker}", eol
    if not close:
        around = _ENCLOSING_QUOTE_RE.search(text, max(0, key.start() - 8), key.start())
        end = _closing_quote(text, pos, eol, around[0]) if around is not None else -1
        if end >= 0:  # "KEY=a b" as one quoted word
            return REDACTED, end
        if key["key"].lower() in _HEADER_KEYS:
            return REDACTED, eol
    if key.start() > 0 and text[key.start() - 1] in "?&":
        query = _QUERY_VALUE_RE.match(text, pos, eol)
        return (REDACTED, query.end()) if query else ("", pos)
    word = _WORD_RE.match(text, pos, eol)
    if word is None:
        return "", pos
    return marker, pos + max(1, len(word[0].rstrip(",;)}]")))


def _scrub_assignments(text: str) -> str:
    out: list[str] = []
    done = 0
    pos = 0
    while (key := _KEY_RE.search(text, pos)) is not None:
        pos = key.end()
        if not is_sensitive_key(key["key"]):
            continue
        replacement, end = _redacted_value(text, key)
        out += [text[done : key.end()], replacement]
        done = pos = end
    return "".join([*out, text[done:]])


def _scrub_known(text: str, secrets: Iterable[str]) -> str:
    """Replace each known value as written, inside JSON, and inside a URL."""
    forms = {
        form
        for secret in secrets
        if len(secret) >= MIN_KNOWN_SECRET_CHARS
        for form in (secret, json.dumps(secret)[1:-1], quote(secret, safe=""))
    }
    # Longest first, so a value that contains another one goes whole.
    for form in sorted(forms, key=lambda f: (-len(f), f)):
        text = text.replace(form, REDACTED)
    return text


def scrub_logs(
    text: str,
    *,
    extra_secrets: Iterable[str] = (),
    redact_emails: bool = True,
) -> str:
    """Scrub known values, secret key/value pairs, URL passwords, tokens, PEM and emails."""
    # Known values first: a pattern below can cut one in two and leave the rest.
    out = _scrub_known(text, extra_secrets)
    out = _PEM_RE.sub("[REDACTED_PEM_BLOCK]", out)
    if "PRIVATE KEY" in out:
        out = _PEM_HEAD_RE.sub("[REDACTED_PEM_BLOCK]", out)
        out = _PEM_TAIL_RE.sub("[REDACTED_PEM_BLOCK]", out)
    out = _URL_CREDENTIALS_RE.sub(rf"\1{REDACTED}@", out)
    out = _BEARER_RE.sub(rf"\1{REDACTED}", out)
    out = _scrub_assignments(out)
    if redact_emails:
        out = _EMAIL_RE.sub("[REDACTED_EMAIL]", out)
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


def raw_exit_status(client: Any, container_name: str) -> tuple[int | None, bool]:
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


@dataclass(frozen=True)
class _Snapshot:
    """What is known about one container at the time of a failure."""

    status: str | None = None
    exit_code: int | None = None
    oom_killed: bool = False
    restart_count: int = 0
    health: str | None = None
    image: str | None = None
    config_hash: str | None = None
    raw_log: str = ""


def _snapshot_from_client(client: Any, name: str, log_lines: int) -> _Snapshot:
    exit_code, oom_killed = raw_exit_status(client, name)
    known = _Snapshot(
        exit_code=exit_code,
        oom_killed=oom_killed,
        raw_log=_extract_logs(client, name, log_lines),
    )
    try:
        state = client.inspect(name)
    except Exception:  # noqa: BLE001 - never lose forensics due to inspect error
        return known
    if not getattr(state, "exists", False):
        return known
    return replace(
        known,
        status=state.status,
        restart_count=int(getattr(state, "restart_count", 0) or 0),
        health=state.health,
        image=state.image,
        config_hash=state.config_hash,
    )


def _snapshot_from_diagnostics(saved: Mapping[str, object]) -> _Snapshot:
    """What the executor saved of a failed canary before it removed the canary."""

    def text(name: str) -> str | None:
        value = saved.get(name)
        return None if value is None else str(value)

    exit_code = saved.get("exit_code")
    restarts = saved.get("restart_count")
    return _Snapshot(
        status=text("status"),
        exit_code=exit_code if isinstance(exit_code, int) else None,
        oom_killed=bool(saved.get("oom_killed")),
        restart_count=restarts if isinstance(restarts, int) else 0,
        health=text("health"),
        image=text("image"),
        config_hash=text("config_hash"),
        raw_log=text("log_tail") or "",
    )


def capture_forensics(
    client: Any,
    container_name: str,
    reason: str,
    manifest_commit: str,
    *,
    log_lines: int = 200,
    forensics_dir: Path | None = None,
    scrub: bool = True,
    extra_secrets: Iterable[str] = (),
    diagnostics: Mapping[str, object] | None = None,
) -> ForensicBundle:
    """Capture container diagnostics + log tail and persist atomically when configured.

    ``diagnostics`` is what the executor saved of a container that is gone by now (a failed
    canary). With it, the container ``container_name`` is not read: that is the healthy old
    one, and its log would explain nothing.
    """
    now = datetime.now(UTC)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", container_name).strip("_") or "container"
    bundle_id = f"{stamp}-{safe_name}-{uuid.uuid4().hex[:8]}"

    seen = (
        _snapshot_from_client(client, container_name, log_lines)
        if diagnostics is None
        else _snapshot_from_diagnostics(diagnostics)
    )
    log_tail = "\n".join(seen.raw_log.splitlines()[-log_lines:])
    if scrub:
        secrets = tuple(extra_secrets)
        log_tail = scrub_logs(log_tail, extra_secrets=secrets)
        reason = scrub_logs(reason, extra_secrets=secrets)

    bundle = ForensicBundle(
        bundle_id=bundle_id,
        captured_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        container_name=container_name,
        reason=reason,
        manifest_commit=manifest_commit,
        status=seen.status,
        exit_code=seen.exit_code,
        oom_killed=seen.oom_killed,
        restart_count=seen.restart_count,
        health=seen.health,
        image=seen.image,
        config_hash=seen.config_hash,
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
