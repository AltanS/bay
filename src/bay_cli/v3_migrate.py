"""Zero-downtime, reversible Bay v2-to-v3 migration engine.

Coordinates incremental one-box-at-a-time migration from the v2 Ansible deploy
path (``engine = "ansible"``) to the v3 ``bayd`` host daemon
(``engine = "bayd"``):

1. :func:`preflight_fleet` inspects ``bay.fleet.toml``, ``bay.compat.json``,
   ``projects/*/bay.lock``, and ``bay.v3.state.json``.
2. :func:`prepare_box_migration` generates/reuses the fleet Ed25519 signing
   keypair and per-box X25519 keypair (private keys in gitignored
   ``.bay-keys/`` mode ``0600``, public keys in ``bay.v3.keys.json``).
3. :func:`verify_zero_restart_adoption` calls ``POST /v1/adopt`` (read-only)
   against the target box's running ``bayd`` to prove every existing v2
   container adopts with ``NoOp`` (zero restarts).
4. :func:`cutover_box` gates on zero-restart verification (refusing cutover on
   any drift unless ``allow_recreate=True``, on a managed container that the
   manifest leaves out unless ``allow_unmanaged=True``, and always when no
   container is checked), applies the signed
   :class:`bay_spec.models.HostManifest`, verifies the v2-compatible deploy
   receipt at ``/var/lib/bay/receipts/<env>.json``, and atomically records
   ``engine = "bayd"`` in ``bay.v3.state.json``.
5. :func:`rollback_box_to_v2` atomically reverts the box marker back to
   ``"ansible"`` while verifying v2 lockfiles and ``services.yml`` remain
   intact.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bay_cli import compat
from bay_cli.utils.atomic import atomic_write_text
from bay_cli.v3_client import DEFAULT_APPLY_TIMEOUT, is_connect_failure, open_bayd_url
from bay_spec.compiler import compile_box_manifest
from bay_spec.models import HostManifest
from bay_spec.secrets import generate_box_keypair
from bay_spec.signing import generate_signing_keypair, sign_manifest

STATE_FILE = "bay.v3.state.json"
STATE_SCHEMA_VERSION = 1
KEYS_PUBLIC_FILE = "bay.v3.keys.json"
KEYS_SCHEMA_VERSION = 1
KEYS_PRIVATE_DIR = ".bay-keys"
SIGNING_KEY_FILENAME = "signing.ed25519.key"
FLEET_FILE = "bay.fleet.toml"
GENERATED_SERVICES = Path("group_vars") / "all" / "services.yml"

ENGINE_ANSIBLE = "ansible"
ENGINE_BAYD = "bayd"

_CANARY_HINTS = ("staging", "canary", "sandbox", "dev", "preview")
_INFRA_HINTS = ("infra", "headscale", "gateway", "control", "core", "bastion", "registry")


class BaydClientError(RuntimeError):
    """Raised when an HTTP call to ``bayd`` fails or returns an error status.

    ``connect_failed`` means that the request never reached the box.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        connect_failed: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.connect_failed = connect_failed

    @property
    def outcome_unknown(self) -> bool:
        """The box may have done the work: it got the request, but gave no readable answer."""
        return not self.connect_failed and (self.status_code is None or self.status_code < 400)


def _now_rfc3339() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _key_fingerprint(public_key_b64: str) -> str:
    digest = hashlib.sha256(public_key_b64.encode("ascii")).hexdigest()[:12]
    return f"bay-ed25519-{digest}"


def _normalize_url(bayd_url: str) -> str:
    url = bayd_url.strip().rstrip("/")
    if not url:
        raise ValueError("bayd_url must be non-empty")
    if not (url.startswith("http://") or url.startswith("https://")):
        url = f"http://{url}"
    return url


def _http_request_json(
    base_url: str,
    method: str,
    path: str,
    payload: Mapping[str, Any] | None = None,
    *,
    token: str | None = None,
    device: str | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    url = f"{_normalize_url(base_url)}{path}"
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if device:
        headers["X-Tailnet-Device"] = device

    body: bytes | None = None
    if payload is not None:
        body = json.dumps(dict(payload), sort_keys=True).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    req = urllib.request.Request(url, data=body, headers=headers, method=method.upper())
    try:
        with open_bayd_url(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            status = int(resp.status)
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        detail = err_body.strip()
        try:
            parsed_err = json.loads(err_body)
            if isinstance(parsed_err, Mapping) and parsed_err.get("error"):
                detail = str(parsed_err["error"])
        except ValueError:
            pass
        raise BaydClientError(
            f"bayd {method.upper()} {path} failed with HTTP {exc.code}: {detail}",
            status_code=int(exc.code),
        ) from exc
    except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
        reason = getattr(exc, "reason", None) or str(exc)
        connect_failed = is_connect_failure(exc)
        what = "unable to reach bayd at" if connect_failed else "no complete answer from bayd at"
        raise BaydClientError(f"{what} {url}: {reason}", connect_failed=connect_failed) from exc

    try:
        parsed = json.loads(raw) if raw.strip() else {}
    except ValueError as exc:
        raise BaydClientError(
            f"bayd {method.upper()} {path} returned invalid JSON (HTTP {status})",
            status_code=status,
        ) from exc
    if not isinstance(parsed, Mapping):
        raise BaydClientError(
            f"bayd {method.upper()} {path} returned non-object JSON",
            status_code=status,
        )
    return dict(parsed)


def _call_bayd(
    bayd_url: str,
    method: str,
    path: str,
    payload: Mapping[str, Any] | None = None,
    *,
    token: str | None = None,
    device: str | None = None,
    client: Any | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    if client is None:
        return _http_request_json(
            bayd_url,
            method,
            path,
            payload,
            token=token,
            device=device,
            timeout=timeout,
        )
    req_fn = getattr(client, "request_json", None)
    if callable(req_fn):
        res = req_fn(method, path, payload, token=token, device=device, timeout=timeout)
        if not isinstance(res, Mapping):
            raise BaydClientError("injected client.request_json returned non-mapping")
        return dict(res)
    if method.upper() == "POST":
        post_fn = getattr(client, "post_json", None)
        if callable(post_fn):
            res = post_fn(path, payload or {})
            if not isinstance(res, Mapping):
                raise BaydClientError("injected client.post_json returned non-mapping")
            return dict(res)
    if method.upper() == "GET":
        get_fn = getattr(client, "get_json", None)
        if callable(get_fn):
            res = get_fn(path)
            if not isinstance(res, Mapping):
                raise BaydClientError("injected client.get_json returned non-mapping")
            return dict(res)
    if callable(client):
        res = client(method, path, payload)
        if not isinstance(res, Mapping):
            raise BaydClientError("injected callable client returned non-mapping")
        return dict(res)
    raise TypeError(f"unsupported bayd client object: {type(client).__name__}")


# ── Report Dataclasses ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class BoxPreflightStatus:
    """Migration readiness summary for one box in a fleet."""

    box_name: str
    env: str
    engine: str = ENGINE_ANSIBLE
    endpoint: str | None = None
    migrated_at: str | None = None
    projects: tuple[str, ...] = ()
    has_box_key: bool = False
    ready: bool = True
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "box_name": self.box_name,
            "env": self.env,
            "engine": self.engine,
            "endpoint": self.endpoint,
            "migrated_at": self.migrated_at,
            "projects": list(self.projects),
            "has_box_key": self.has_box_key,
            "ready": self.ready,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class MigrationPreflightReport:
    """Fleet-wide readiness and engine inventory report for v2-to-v3 migration."""

    ok: bool
    fleet_dir: str
    fleet_name: str
    env: str
    compat_version: str | None
    compat_state: str
    has_signing_key: bool
    v2_boxes: tuple[str, ...]
    v3_boxes: tuple[str, ...]
    boxes: tuple[BoxPreflightStatus, ...]
    lockfiles_checked: int
    recommended_order: tuple[str, ...] = ()
    issues: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "fleet_dir": self.fleet_dir,
            "fleet_name": self.fleet_name,
            "env": self.env,
            "compat_version": self.compat_version,
            "compat_state": self.compat_state,
            "has_signing_key": self.has_signing_key,
            "v2_boxes": list(self.v2_boxes),
            "v3_boxes": list(self.v3_boxes),
            "boxes": [b.to_dict() for b in self.boxes],
            "lockfiles_checked": self.lockfiles_checked,
            "recommended_order": list(self.recommended_order),
            "issues": list(self.issues),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class BoxAdoptionReport:
    """Read-only zero-restart adoption verdict returned by ``POST /v1/adopt``."""

    ok: bool
    box_name: str
    bayd_url: str
    manifest_id: str
    checked_at: str
    zero_restart_adopted: tuple[str, ...] = ()
    would_recreate: tuple[dict[str, Any], ...] = ()
    unmanaged_or_orphaned: tuple[str, ...] = ()
    safe_for_zero_downtime_cutover: bool = False
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "box_name": self.box_name,
            "bayd_url": self.bayd_url,
            "manifest_id": self.manifest_id,
            "checked_at": self.checked_at,
            "zero_restart_adopted": list(self.zero_restart_adopted),
            "would_recreate": [dict(item) for item in self.would_recreate],
            "unmanaged_or_orphaned": list(self.unmanaged_or_orphaned),
            "safe_for_zero_downtime_cutover": self.safe_for_zero_downtime_cutover,
            "error": self.error,
        }


@dataclass(frozen=True)
class MigrationResult:
    """Outcome of a single box's cutover from v2 Ansible to v3 ``bayd``."""

    ok: bool
    box_name: str
    endpoint: str
    engine: str
    migrated_at: str | None
    manifest_id: str
    adoption_report: BoxAdoptionReport
    apply_result: dict[str, Any] | None = None
    receipt_verified: bool = False
    receipt_path: str | None = None
    refused_reason: str | None = None
    state_path: str | None = None
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "box_name": self.box_name,
            "endpoint": self.endpoint,
            "engine": self.engine,
            "migrated_at": self.migrated_at,
            "manifest_id": self.manifest_id,
            "adoption_report": self.adoption_report.to_dict(),
            "apply_result": dict(self.apply_result) if self.apply_result is not None else None,
            "receipt_verified": self.receipt_verified,
            "receipt_path": self.receipt_path,
            "refused_reason": self.refused_reason,
            "state_path": self.state_path,
            "warnings": list(self.warnings),
        }


# ── State & Key Helpers ──────────────────────────────────────────────────────


def state_file_path(fleet_dir: str | Path) -> Path:
    return Path(fleet_dir) / STATE_FILE


def keys_public_path(fleet_dir: str | Path) -> Path:
    return Path(fleet_dir) / KEYS_PUBLIC_FILE


def keys_private_dir(fleet_dir: str | Path) -> Path:
    return Path(fleet_dir) / KEYS_PRIVATE_DIR


def load_v3_state(fleet_dir: str | Path) -> dict[str, Any]:
    """Load ``bay.v3.state.json`` or return a fresh empty state document."""
    path = state_file_path(fleet_dir)
    if not path.is_file():
        return {"schema_version": STATE_SCHEMA_VERSION, "boxes": {}}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError(f"{path} must contain a JSON object")
    boxes = raw.get("boxes")
    return {
        "schema_version": int(raw.get("schema_version", STATE_SCHEMA_VERSION)),
        "boxes": {str(k): dict(v) for k, v in boxes.items() if isinstance(v, Mapping)}
        if isinstance(boxes, Mapping)
        else {},
    }


def save_v3_state(fleet_dir: str | Path, state: Mapping[str, Any]) -> Path:
    """Persist ``bay.v3.state.json`` atomically."""
    path = state_file_path(fleet_dir)
    payload = {
        "schema_version": int(state.get("schema_version", STATE_SCHEMA_VERSION)),
        "boxes": dict(state.get("boxes") or {}),
    }
    return atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n", mode=0o644)


def load_public_keys(fleet_dir: str | Path) -> dict[str, Any]:
    """Load ``bay.v3.keys.json`` or return an empty public-key document."""
    path = keys_public_path(fleet_dir)
    if not path.is_file():
        return {
            "schema_version": KEYS_SCHEMA_VERSION,
            "signing_key_id": "",
            "signing_public_key_b64": "",
            "authorized_signers": {},
            "boxes": {},
        }
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError(f"{path} must contain a JSON object")
    raw_boxes = raw.get("boxes")
    raw_signers = raw.get("authorized_signers")
    authorized_signers: dict[str, str] = {}
    if isinstance(raw_signers, Mapping):
        for k, v in raw_signers.items():
            name = str(k).strip()
            if not name:
                continue
            if isinstance(v, str) and v.strip():
                authorized_signers[name] = v.strip()
            elif isinstance(v, Mapping) and isinstance(v.get("public_key_b64"), str):
                pub = v["public_key_b64"].strip()
                if pub:
                    authorized_signers[name] = pub
    return {
        "schema_version": int(raw.get("schema_version", KEYS_SCHEMA_VERSION)),
        "signing_key_id": str(raw.get("signing_key_id") or ""),
        "signing_public_key_b64": str(raw.get("signing_public_key_b64") or ""),
        "authorized_signers": dict(sorted(authorized_signers.items())),
        "boxes": {str(k): dict(v) for k, v in raw_boxes.items() if isinstance(v, Mapping)}
        if isinstance(raw_boxes, Mapping)
        else {},
    }


def box_engine(fleet_dir: str | Path, box_name: str) -> str:
    """Return the active engine (``"ansible"`` or ``"bayd"``) for ``box_name``."""
    try:
        state = load_v3_state(fleet_dir)
    except (OSError, ValueError):
        return ENGINE_ANSIBLE
    entry = state["boxes"].get(box_name)
    if isinstance(entry, Mapping) and entry.get("engine") == ENGINE_BAYD:
        return ENGINE_BAYD
    return ENGINE_ANSIBLE


def _load_fleet_toml(fleet_root: Path) -> dict[str, Any]:
    path = fleet_root / FLEET_FILE
    if not path.is_file():
        raise FileNotFoundError(f"missing {FLEET_FILE} in {fleet_root}")
    parsed = tomllib.loads(path.read_text(encoding="utf-8"))
    if not isinstance(parsed, Mapping):
        raise ValueError(f"{FLEET_FILE} must decode to a TOML table")
    return dict(parsed)


def _require_known_box(fleet_root: Path, box_name: str) -> dict[str, Any]:
    """The fleet document, once ``box_name`` is in its ``[boxes]``. Raises ValueError if not.

    Every step that writes for a box calls this first. A typo must not leave an
    entry in ``bay.v3.state.json`` or a key for a box that does not exist.
    """
    fleet_doc = _load_fleet_toml(fleet_root)
    raw_boxes = fleet_doc.get("boxes")
    known = sorted(str(k) for k in raw_boxes) if isinstance(raw_boxes, Mapping) else []
    if box_name not in known:
        raise ValueError(
            f"box {box_name!r} not found in {FLEET_FILE} (known: {', '.join(known) or 'none'})"
        )
    return fleet_doc


def _box_rollout_rank(box_name: str, box_cfg: Mapping[str, Any]) -> tuple[int, str]:
    lower = box_name.lower()
    box_env = str(box_cfg.get("env") or "").lower()
    role = str(box_cfg.get("role") or "").lower()
    if any(hint in lower for hint in _CANARY_HINTS) or any(
        hint in box_env for hint in _CANARY_HINTS
    ):
        return (0, box_name)
    if (
        any(hint in lower for hint in _INFRA_HINTS)
        or role in ("infra", "gateway", "control")
        or bool(box_cfg.get("headscale"))
    ):
        return (2, box_name)
    return (1, box_name)


def _ensure_fleet_gitignore_entry(fleet_root: Path, entry: str) -> bool:
    gitignore = fleet_root / ".gitignore"
    existing_lines: list[str] = []
    if gitignore.is_file():
        existing_lines = gitignore.read_text(encoding="utf-8").splitlines()
    normalized = {line.strip().rstrip("/") for line in existing_lines if line.strip()}
    if entry.strip().rstrip("/") in normalized:
        return False
    new_text = "\n".join(existing_lines) + ("\n" if existing_lines else "") + f"{entry}\n"
    atomic_write_text(gitignore, new_text, mode=0o644)
    return True


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    gitignore = path / ".gitignore"
    if not gitignore.is_file():
        atomic_write_text(gitignore, "*\n", mode=0o600)


def _load_signing_private_key(fleet_root: Path) -> tuple[str, str] | None:
    from bay_cli.v3_control import load_local_signing_key

    return load_local_signing_key(fleet_root)


def _is_valid_v2_receipt(receipt: object, expected_env: str) -> bool:
    if not isinstance(receipt, Mapping):
        return False
    if receipt.get("receipt_version") != 1:
        return False
    if str(receipt.get("env") or "") != expected_env:
        return False
    if receipt.get("result") != "ok":
        return False
    return isinstance(receipt.get("containers"), list)


# ── Core Migration Operations ────────────────────────────────────────────────


def preflight_fleet(
    fleet_dir: str | Path,
    env: str,
    boxes: Sequence[str] | None = None,
) -> MigrationPreflightReport:
    """Inspect a fleet repo and classify boxes into v2 (ansible) vs v3 (bayd)."""
    fleet_root = Path(fleet_dir)
    issues: list[str] = []
    warnings: list[str] = []

    try:
        fleet_doc = _load_fleet_toml(fleet_root)
    except (OSError, ValueError) as exc:
        return MigrationPreflightReport(
            ok=False,
            fleet_dir=str(fleet_root),
            fleet_name="",
            env=env,
            compat_version=None,
            compat_state="unknown",
            has_signing_key=False,
            v2_boxes=(),
            v3_boxes=(),
            boxes=(),
            lockfiles_checked=0,
            recommended_order=(),
            issues=(str(exc),),
            warnings=(),
        )

    fleet_name = str(fleet_doc.get("name") or fleet_root.name)

    # Check bay.compat.json
    compat_path = fleet_root / compat.COMPAT_FILE
    compat_version: str | None = None
    compat_state = compat.MISSING
    if compat_path.is_file():
        try:
            compat_doc = json.loads(compat_path.read_text(encoding="utf-8"))
            if not isinstance(compat_doc, Mapping) or "deployed_with" not in compat_doc:
                compat_state = compat.INVALID
                issues.append(f"{compat.COMPAT_FILE}: missing 'deployed_with' field")
            else:
                compat_version = str(compat_doc["deployed_with"])
                if compat.parse_version(compat_version) is None:
                    compat_state = compat.INVALID
                    issues.append(
                        f"{compat.COMPAT_FILE}: invalid version {compat_version!r}"
                    )
                else:
                    compat_state = compat.SAME
        except (OSError, ValueError) as exc:
            compat_state = compat.INVALID
            issues.append(f"{compat.COMPAT_FILE}: unreadable ({exc})")
    else:
        warnings.append(f"{compat.COMPAT_FILE} not found; fleet version floor not yet pinned")

    # Load v3 state and public keys
    try:
        v3_state = load_v3_state(fleet_root)
    except (OSError, ValueError) as exc:
        issues.append(f"{STATE_FILE}: {exc}")
        v3_state = {"schema_version": STATE_SCHEMA_VERSION, "boxes": {}}

    try:
        pub_keys = load_public_keys(fleet_root)
    except (OSError, ValueError) as exc:
        issues.append(f"{KEYS_PUBLIC_FILE}: {exc}")
        pub_keys = {"signing_public_key_b64": "", "boxes": {}}

    has_signing_key = bool(
        pub_keys.get("signing_public_key_b64") or pub_keys.get("authorized_signers")
    )

    # Inspect projects/*/bay.lock
    projects_by_box: dict[str, list[str]] = {}
    lockfiles_checked = 0
    projects_dir = fleet_root / "projects"
    if projects_dir.is_dir():
        for lock_path in sorted(projects_dir.glob("*/bay.lock")):
            lockfiles_checked += 1
            proj_name = lock_path.parent.name
            try:
                lock_doc = json.loads(lock_path.read_text(encoding="utf-8"))
                if not isinstance(lock_doc, Mapping):
                    issues.append(f"{lock_path.relative_to(fleet_root)}: must be a JSON object")
                    continue
                lock_envs = lock_doc.get("envs")
                if isinstance(lock_envs, Mapping):
                    env_block = lock_envs.get(env)
                    if isinstance(env_block, Mapping) and env_block.get("box"):
                        pinned_box = str(env_block["box"])
                        projects_by_box.setdefault(pinned_box, []).append(proj_name)
            except (OSError, ValueError) as exc:
                issues.append(f"{lock_path.relative_to(fleet_root)}: invalid JSON ({exc})")

    raw_boxes = fleet_doc.get("boxes")
    all_boxes: dict[str, Mapping[str, Any]] = (
        {str(k): v for k, v in raw_boxes.items() if isinstance(v, Mapping)}
        if isinstance(raw_boxes, Mapping)
        else {}
    )
    if not all_boxes:
        issues.append(f"{FLEET_FILE}: defines no [boxes.<name>] entries")

    if boxes is not None:
        selected_names: list[str] = []
        for req_box in boxes:
            if req_box not in all_boxes:
                issues.append(f"box {req_box!r} not found in {FLEET_FILE}")
            else:
                selected_names.append(req_box)
    else:
        selected_names = [
            name
            for name, cfg in all_boxes.items()
            if not env or str(cfg.get("env") or env) == env
        ]
        # If no box matched the specific env filter, include all boxes so operators
        # still see multi-env fleets (e.g. staging + production) cleanly.
        if not selected_names and all_boxes:
            selected_names = list(all_boxes.keys())

    box_statuses: list[BoxPreflightStatus] = []
    v2_boxes: list[str] = []
    v3_boxes: list[str] = []
    state_boxes = v3_state.get("boxes", {})
    key_boxes = pub_keys.get("boxes", {})

    for bname in sorted(selected_names):
        bcfg = all_boxes[bname]
        b_env = str(bcfg.get("env") or env)
        st_entry = state_boxes.get(bname) if isinstance(state_boxes, Mapping) else None
        st_map = st_entry if isinstance(st_entry, Mapping) else {}
        eng = ENGINE_BAYD if st_map.get("engine") == ENGINE_BAYD else ENGINE_ANSIBLE
        endpoint = str(st_map["endpoint"]) if st_map.get("endpoint") else None
        migrated_at = str(st_map["migrated_at"]) if st_map.get("migrated_at") else None
        has_box_key = bname in key_boxes and bool(
            (key_boxes.get(bname) or {}).get("public_key_b64")
        )
        b_warnings: list[str] = []
        if eng == ENGINE_ANSIBLE and not has_box_key:
            b_warnings.append(f"run `bay migrate prepare {bname}` to provision box keys")
        if eng == ENGINE_BAYD:
            v3_boxes.append(bname)
        else:
            v2_boxes.append(bname)
        box_statuses.append(
            BoxPreflightStatus(
                box_name=bname,
                env=b_env,
                engine=eng,
                endpoint=endpoint,
                migrated_at=migrated_at,
                projects=tuple(sorted(projects_by_box.get(bname, ()))),
                has_box_key=has_box_key,
                ready=len(issues) == 0,
                warnings=tuple(b_warnings),
            )
        )

    recommended = tuple(
        sorted(v2_boxes, key=lambda n: _box_rollout_rank(n, all_boxes.get(n, {})))
    )

    return MigrationPreflightReport(
        ok=len(issues) == 0,
        fleet_dir=str(fleet_root),
        fleet_name=fleet_name,
        env=env,
        compat_version=compat_version,
        compat_state=compat_state,
        has_signing_key=has_signing_key,
        v2_boxes=tuple(v2_boxes),
        v3_boxes=tuple(v3_boxes),
        boxes=tuple(box_statuses),
        lockfiles_checked=lockfiles_checked,
        recommended_order=recommended,
        issues=tuple(issues),
        warnings=tuple(warnings),
    )


def prepare_box_migration(
    fleet_dir: str | Path,
    box_name: str,
    *,
    generate_keys: bool = True,
    endpoint: str | None = None,
) -> dict[str, Any]:
    """Generate/reuse Ed25519 fleet signing & X25519 box keys and emit role vars.

    A published public key is never replaced. The boxes already trust it, and a
    second workstation has no private keys only because they are not in git.
    ``warnings`` says which private key is missing here.
    """
    fleet_root = Path(fleet_dir)
    _require_known_box(fleet_root, box_name)

    priv_dir = keys_private_dir(fleet_root)
    pub_path = keys_public_path(fleet_root)
    pub_doc = load_public_keys(fleet_root)

    signing_key_created = False
    box_key_created = False
    gitignore_updated = False
    signing_pub = str(pub_doc.get("signing_public_key_b64") or "")
    signing_key_id = str(pub_doc.get("signing_key_id") or "")
    authorized_signers: dict[str, str] = dict(pub_doc.get("authorized_signers") or {})

    box_entries = dict(pub_doc.get("boxes") or {})
    existing_box_entry = box_entries.get(box_name)
    box_pub = (
        str(existing_box_entry.get("public_key_b64") or "")
        if isinstance(existing_box_entry, Mapping)
        else ""
    )

    signing_priv_path = priv_dir / SIGNING_KEY_FILENAME
    box_priv_dir = priv_dir / "boxes"
    box_priv_path = box_priv_dir / f"{box_name}.x25519.key"
    # `bay v3 keys init` and `keys rotate` keep the same key under another name.
    v3_box_priv_path = priv_dir / f"box-{box_name}.key"
    if not box_priv_path.is_file() and v3_box_priv_path.is_file():
        box_priv_path = v3_box_priv_path
    warnings: list[str] = []

    if generate_keys:
        gitignore_updated = _ensure_fleet_gitignore_entry(fleet_root, f"{KEYS_PRIVATE_DIR}/")
        _ensure_private_dir(priv_dir)
        box_priv_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(box_priv_dir, 0o700)

        if signing_pub:
            if _load_signing_private_key(fleet_root) is None:
                warnings.append(
                    f"{KEYS_PUBLIC_FILE} has a fleet signing key, but its private key is not on "
                    f"this machine. The published key stays. Copy {KEYS_PRIVATE_DIR}/ from the "
                    "machine that has it, or add this machine with `bay v3 keys add-signer`."
                )
        else:
            signing_pub, signing_priv = generate_signing_keypair()
            signing_key_id = _key_fingerprint(signing_pub)
            atomic_write_text(
                signing_priv_path,
                json.dumps(
                    {
                        "key_id": signing_key_id,
                        "alg": "ed25519",
                        "public_key_b64": signing_pub,
                        "private_key_b64": signing_priv,
                        "created_at": _now_rfc3339(),
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n",
                mode=0o600,
            )
            signing_key_created = True

        if box_pub:
            if not box_priv_path.is_file():
                warnings.append(
                    f"{KEYS_PUBLIC_FILE} has a key for box {box_name!r}, but its private key is "
                    f"not on this machine. The published key stays. Copy {KEYS_PRIVATE_DIR}/ from "
                    "the machine that has it."
                )
        else:
            # A new key goes to its own file, never over a `box-<name>.key`.
            box_priv_path = box_priv_dir / f"{box_name}.x25519.key"
            box_pub, box_priv = generate_box_keypair()
            now = _now_rfc3339()
            atomic_write_text(
                box_priv_path,
                json.dumps(
                    {
                        "box": box_name,
                        "alg": "x25519",
                        "public_key_b64": box_pub,
                        "private_key_b64": box_priv,
                        "created_at": now,
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n",
                mode=0o600,
            )
            box_entries[box_name] = {
                "alg": "x25519",
                "public_key_b64": box_pub,
                "created_at": now,
            }
            box_key_created = True

        if signing_key_created or box_key_created:
            pub_payload = {
                "schema_version": KEYS_SCHEMA_VERSION,
                "signing_key_id": signing_key_id,
                "signing_public_key_b64": signing_pub,
                "authorized_signers": dict(sorted(authorized_signers.items())),
                "boxes": box_entries,
            }
            atomic_write_text(
                pub_path,
                json.dumps(pub_payload, indent=2, sort_keys=True) + "\n",
                mode=0o644,
            )

    target_endpoint = endpoint or "http://127.0.0.1:9443"
    role_vars: dict[str, Any] = {
        "bayd_enabled": True,
        "bayd_box_name": box_name,
        "bayd_port": 9443,
        "bayd_signing_public_key_b64": signing_pub,
        "bayd_authorized_signers": dict(sorted(authorized_signers.items())),
        "bayd_require_signed_manifests": bool(signing_pub or authorized_signers),
        "bayd_traefik_provider_enabled": False,
        "bayd_auth_mode": "bearer",
    }

    next_steps = [
        (
            f"Add bayd role vars for '{box_name}' (with bayd_enabled: true and "
            f"vaulted bayd_box_private_key_b64 from {box_priv_path}) and run "
            "`bay deploy --tags bayd` (zero container restarts)."
        ),
        (
            f"Verify zero-restart adoption: "
            f"`bay migrate verify {box_name} --endpoint {target_endpoint}`."
        ),
        (
            f"Cut over '{box_name}' to bayd: "
            f"`bay migrate cutover {box_name} --endpoint {target_endpoint}`."
        ),
    ]

    return {
        "ok": True,
        "box_name": box_name,
        "keys_public_path": str(pub_path),
        "keys_private_dir": str(priv_dir),
        "gitignore_updated": gitignore_updated,
        "signing_private_key_path": str(signing_priv_path),
        "box_private_key_path": str(box_priv_path),
        "signing_key_id": signing_key_id,
        "signing_public_key_b64": signing_pub,
        "authorized_signers": dict(sorted(authorized_signers.items())),
        "box_public_key_b64": box_pub,
        "signing_key_created": signing_key_created,
        "box_key_created": box_key_created,
        "ansible_role_vars": role_vars,
        "warnings": warnings,
        "next_steps": next_steps,
    }


def verify_zero_restart_adoption(
    manifest: HostManifest,
    bayd_url: str,
    *,
    token: str | None = None,
    device: str | None = None,
    client: Any | None = None,
    timeout: float = 15.0,
    allow_unmanaged: bool = False,
) -> BoxAdoptionReport:
    """Call ``POST /v1/adopt`` (read-only) and classify NoOp vs would-recreate.

    Safe means that at least one container was checked, none would restart, and
    the manifest leaves out no managed container. ``allow_unmanaged`` accepts the
    containers in ``unmanaged_or_orphaned`` after the operator checked that list.
    """
    normalized_url = _normalize_url(bayd_url)
    try:
        resp = _call_bayd(
            normalized_url,
            "POST",
            "/v1/adopt",
            {"manifest": manifest.to_dict()},
            token=token,
            device=device,
            client=client,
            timeout=timeout,
        )
    except BaydClientError as exc:
        return BoxAdoptionReport(
            ok=False,
            box_name=manifest.box_name,
            bayd_url=normalized_url,
            manifest_id=manifest.manifest_id,
            checked_at=_now_rfc3339(),
            safe_for_zero_downtime_cutover=False,
            error=str(exc),
        )

    ok = bool(resp.get("ok", False))
    adopted = tuple(str(name) for name in (resp.get("zero_restart_adopted") or ()))
    raw_recreate = resp.get("would_recreate") or ()
    recreate = tuple(dict(item) for item in raw_recreate if isinstance(item, Mapping))
    orphaned = tuple(str(name) for name in (resp.get("unmanaged_or_orphaned") or ()))
    err = str(resp["error"]) if resp.get("error") else None

    return BoxAdoptionReport(
        ok=ok,
        box_name=manifest.box_name,
        bayd_url=normalized_url,
        manifest_id=str(resp.get("manifest_id") or manifest.manifest_id),
        checked_at=str(resp.get("checked_at") or _now_rfc3339()),
        zero_restart_adopted=adopted,
        would_recreate=recreate,
        unmanaged_or_orphaned=orphaned,
        safe_for_zero_downtime_cutover=(
            ok and bool(adopted) and not recreate and (allow_unmanaged or not orphaned)
        ),
        error=err,
    )


def cutover_block_reason(
    adoption: BoxAdoptionReport,
    *,
    allow_recreate: bool = False,
    allow_unmanaged: bool = False,
) -> str | None:
    """Why this adoption report blocks the cutover, or None when nothing does.

    No flag accepts a report with zero containers: it proves nothing, and the
    cutover would store an empty manifest for a box that runs services.
    """
    if not adoption.ok:
        return adoption.error or "adoption verification failed"
    if not adoption.zero_restart_adopted and not adoption.would_recreate:
        left_out = ", ".join(adoption.unmanaged_or_orphaned)
        return (
            "refusing cutover: the manifest has no containers, so nothing was checked"
            + (f" (the box runs {left_out})" if left_out else "")
            + "; pass the full manifest with --manifest"
        )
    if adoption.unmanaged_or_orphaned and not allow_unmanaged:
        return (
            f"refusing cutover: the manifest leaves out {len(adoption.unmanaged_or_orphaned)} "
            f"managed container(s) on the box ({', '.join(adoption.unmanaged_or_orphaned)}); "
            "pass the full manifest with --manifest, or check the list and pass --allow-unmanaged"
        )
    if adoption.would_recreate and not allow_recreate:
        drifted = ", ".join(str(i.get("name") or "unknown") for i in adoption.would_recreate)
        return (
            f"refusing cutover: {len(adoption.would_recreate)} container(s) would "
            f"restart/recreate ({drifted}); reconcile drift or pass --allow-recreate"
        )
    return None


#: Access keys that a v3 route cannot enforce. Dropping one would open the route.
_UNENFORCED_ACCESS_KEYS = ("password", "open", "locked", "limits", "identity")


def _route_domain_and_access(
    name: str, doc: Mapping[str, Any], svc: Mapping[str, Any], env: str
) -> tuple[str, str]:
    """The route of one project as ``(domain, access)``. An empty domain means no route.

    The env block merges into the base block key by key, as v2 does. A mode or
    key that v3 cannot enforce raises ValueError, it never becomes ``public``.
    """
    domain = str(svc.get("domain") or "")
    if not domain:
        return "", "tailnet"
    base = svc.get("access", doc.get("access"))
    access: dict[str, Any] = dict(base) if isinstance(base, Mapping) else {}
    deploy = doc.get("deploy")
    env_block = deploy.get(env) if isinstance(deploy, Mapping) else None
    env_access = env_block.get("access") if isinstance(env_block, Mapping) else None
    if isinstance(env_access, Mapping):
        access.update(env_access)
    mode = access.get("mode")
    if mode == "internal":
        return "", "tailnet"
    if mode not in ("public", "tailnet", "vpn"):
        raise ValueError(
            f"{name}: access mode {mode!r} has no v3 route; use public, tailnet or internal"
        )
    unenforced = [key for key in _UNENFORCED_ACCESS_KEYS if access.get(key)]
    if unenforced:
        raise ValueError(f"{name}: v3 routes cannot enforce access.{', access.'.join(unenforced)}")
    return domain, str(mode)


def load_or_compile_manifest(
    fleet_dir: str | Path,
    box_name: str,
    *,
    env: str | None = None,
    manifest_path: str | Path | None = None,
) -> HostManifest:
    """Load an explicit ``HostManifest`` JSON file or compile one from the fleet."""
    fleet_root = Path(fleet_dir)
    fleet_doc = _require_known_box(fleet_root, box_name)
    if manifest_path is not None:
        mpath = Path(manifest_path)
        return HostManifest.from_json(mpath.read_text(encoding="utf-8"))

    fleet_name = str(fleet_doc.get("name") or fleet_root.name)
    raw_boxes = fleet_doc.get("boxes")
    boxes_map: dict[str, Mapping[str, Any]] = (
        {str(k): v for k, v in raw_boxes.items() if isinstance(v, Mapping)}
        if isinstance(raw_boxes, Mapping)
        else {}
    )
    box_cfg = boxes_map.get(box_name, {})
    target_env = env or str(box_cfg.get("env") or "production")

    pub_keys = load_public_keys(fleet_root)
    box_pub_entry = (pub_keys.get("boxes") or {}).get(box_name)
    box_pub = (
        str(box_pub_entry.get("public_key_b64") or "")
        if isinstance(box_pub_entry, Mapping)
        else None
    )
    signing_pair = _load_signing_private_key(fleet_root)
    signing_priv = signing_pair[0] if signing_pair else None
    signing_key_id = signing_pair[1] if signing_pair else ""

    projects: list[dict[str, Any]] = []
    projects_dir = fleet_root / "projects"
    if projects_dir.is_dir():
        for pdir in sorted(p for p in projects_dir.iterdir() if p.is_dir()):
            toml_path = pdir / "bay.toml"
            lock_path = pdir / "bay.lock"
            if not toml_path.is_file():
                continue
            try:
                pdoc = tomllib.loads(toml_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if lock_path.is_file():
                try:
                    ldoc = json.loads(lock_path.read_text(encoding="utf-8"))
                    pinned = ((ldoc.get("envs") or {}).get(target_env) or {}).get("box")
                    if pinned and str(pinned) != box_name:
                        continue
                except (OSError, ValueError):
                    pass
            svc = pdoc.get("service") if isinstance(pdoc.get("service"), Mapping) else pdoc
            if isinstance(svc, Mapping) and svc.get("image"):
                name = str(svc.get("name") or pdir.name)
                domain, access = _route_domain_and_access(name, pdoc, svc, target_env)
                projects.append(
                    {
                        "name": name,
                        "image": str(svc["image"]),
                        "box": box_name,
                        "port": int(svc.get("port") or 8080),
                        "domain": domain,
                        "access": access,
                    }
                )

    return compile_box_manifest(
        fleet_name=fleet_name,
        box_name=box_name,
        env=target_env,
        projects=projects,
        boxes=boxes_map,
        box_public_key_b64=box_pub or None,
        signing_private_key_b64=signing_priv,
        signer_key_id=signing_key_id,
    )


def _is_receipt_of(
    receipt: object, manifest: HostManifest, before: Mapping[str, Any] | None
) -> bool:
    """True when ``receipt`` is the one that the apply of ``manifest`` wrote.

    A receipt with a ``manifest_id`` is compared by that ID. The bayd on the
    boxes today reports none. ``adoption_status.manifest_id`` is no proof: the
    adoption check that runs before the apply writes it. So the receipt must be
    newer than ``before`` (the receipt from just before the apply) and must list
    the same containers with the same images and config hashes. Only bayd writes
    a receipt without ``framework_commit``, so a v2 deploy never matches.
    """
    if not isinstance(receipt, Mapping):
        return False
    if receipt.get("manifest_id"):
        return bool(receipt["manifest_id"] == manifest.manifest_id)
    rows = receipt.get("containers")
    if not isinstance(rows, list) or not receipt.get("deployed_at"):
        return False
    if before is not None and receipt["deployed_at"] == before.get("deployed_at"):
        return False
    ran = sorted(
        (str(r.get("name")), str(r.get("image_ref")), str(r.get("config_hash")))
        for r in rows
        if isinstance(r, Mapping)
    )
    return (
        ran == sorted((c.name, c.image, c.config_hash) for c in manifest.containers)
        and receipt.get("framework_commit") is None
        and (receipt.get("fleet_commit") or "") == manifest.fleet_commit
        and receipt.get("env") == (manifest.env or "production")
    )


def _wait_for_receipt(
    read_receipt: Callable[[], Any],
    manifest: HostManifest,
    before: Mapping[str, Any] | None,
    *,
    confirm_timeout: float,
    poll_interval: float,
) -> Mapping[str, Any] | None:
    """Poll until the box shows the receipt of ``manifest``, or None at the time limit."""
    deadline = time.monotonic() + confirm_timeout
    while True:
        try:
            receipt = read_receipt()
        except BaydClientError:
            receipt = None  # the box is busy or restarts bayd: ask again
        if isinstance(receipt, Mapping) and _is_receipt_of(receipt, manifest, before):
            return receipt
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(poll_interval, remaining))


def cutover_box(
    fleet_dir: str | Path,
    box_name: str,
    endpoint: str,
    *,
    allow_recreate: bool = False,
    allow_unmanaged: bool = False,
    client: Any | None = None,
    manifest: HostManifest | None = None,
    token: str | None = None,
    device: str | None = None,
    timeout: float = 30.0,
    apply_timeout: float = DEFAULT_APPLY_TIMEOUT,
    confirm_timeout: float = DEFAULT_APPLY_TIMEOUT,
    poll_interval: float = 5.0,
) -> MigrationResult:
    """Verify zero-restart adoption, apply signed manifest, verify receipt, switch to bayd.

    The apply is sent once. When its answer does not arrive in ``apply_timeout``,
    the box can still be at work, so the receipt is read for up to
    ``confirm_timeout`` more seconds. Without proof the engine is not recorded.
    """
    fleet_root = Path(fleet_dir)
    normalized_url = _normalize_url(endpoint)
    _require_known_box(fleet_root, box_name)
    load_v3_state(fleet_root)  # an unreadable state file must stop this before the apply

    active_manifest = (
        manifest
        if manifest is not None
        else load_or_compile_manifest(fleet_root, box_name)
    )
    if active_manifest.signature is None:
        signing_pair = _load_signing_private_key(fleet_root)
        if signing_pair is not None:
            active_manifest = sign_manifest(
                active_manifest,
                signing_pair[0],
                key_id=signing_pair[1],
            )

    adoption = verify_zero_restart_adoption(
        active_manifest,
        normalized_url,
        token=token,
        device=device,
        client=client,
        timeout=timeout,
        allow_unmanaged=allow_unmanaged,
    )
    target_env = active_manifest.env or "production"

    def refused(reason: str, **extra: Any) -> MigrationResult:
        return MigrationResult(
            ok=False,
            box_name=box_name,
            endpoint=normalized_url,
            engine=box_engine(fleet_root, box_name),
            migrated_at=None,
            manifest_id=active_manifest.manifest_id,
            adoption_report=adoption,
            refused_reason=reason,
            **extra,
        )

    def read_receipt() -> Any:
        status = _call_bayd(
            normalized_url,
            "GET",
            f"/v1/status?{urllib.parse.urlencode({'env': target_env})}",
            None,
            token=token,
            device=device,
            client=client,
            timeout=timeout,
        )
        return status.get("receipt")

    blocked = cutover_block_reason(
        adoption, allow_recreate=allow_recreate, allow_unmanaged=allow_unmanaged
    )
    if blocked is not None:
        return refused(blocked)

    # The receipt from before the apply, to tell an old one from the new one.
    try:
        before = read_receipt()
    except BaydClientError as exc:
        return refused(f"cannot read /v1/status, so nothing was applied: {exc}")

    warnings: list[str] = []
    apply_resp: dict[str, Any] | None = None
    try:
        apply_resp = _call_bayd(
            normalized_url,
            "POST",
            "/v1/apply",
            {"manifest": active_manifest.to_dict(), "remove_orphans": False},
            token=token,
            device=device,
            client=client,
            timeout=max(timeout, apply_timeout),
        )
    except BaydClientError as exc:
        if not exc.outcome_unknown:
            return refused(f"apply failed: {exc}")
        receipt = _wait_for_receipt(
            read_receipt,
            active_manifest,
            before if isinstance(before, Mapping) else None,
            confirm_timeout=confirm_timeout,
            poll_interval=poll_interval,
        )
        if receipt is None:
            return refused(
                f"the result of the apply is unknown ({exc}). The box may still be working, "
                f"and {STATE_FILE} was not changed. Check the box with "
                f"`bay v3 status {target_env} --box {box_name}` before you do anything else"
            )
        if receipt.get("result") != "ok":
            return refused(f"apply failed on the box, its receipt says so ({exc})")
        warnings.append(f"no answer to the apply ({exc}); the receipt on the box confirms it")

    if apply_resp is not None and not apply_resp.get("ok"):
        return refused(
            str(apply_resp.get("error") or "bayd /v1/apply returned ok=false"),
            apply_result=apply_resp,
        )

    # Verify v2-compatible receipt via GET /v1/status?env=<env>
    receipt_verified = False
    receipt_path_str = (
        str(apply_resp["receipt_path"])
        if apply_resp is not None and apply_resp.get("receipt_path")
        else None
    )
    try:
        receipt_verified = _is_valid_v2_receipt(read_receipt(), target_env)
    except BaydClientError as exc:
        warnings.append(f"could not inspect receipt via /v1/status: {exc}")

    if not receipt_verified:
        return refused(
            "v2-compatible deploy receipt verification failed after apply",
            apply_result=apply_resp,
            receipt_path=receipt_path_str,
            warnings=tuple(warnings),
        )

    migrated_at = _now_rfc3339()
    state = load_v3_state(fleet_root)
    prev_box = state["boxes"].get(box_name)
    prev_history = (
        list(prev_box.get("rollback_history") or ())
        if isinstance(prev_box, Mapping)
        else []
    )
    state["boxes"][box_name] = {
        "engine": ENGINE_BAYD,
        "endpoint": normalized_url,
        "env": target_env,
        "migrated_at": migrated_at,
        "manifest_id": active_manifest.manifest_id,
        "zero_restart_adopted": list(adoption.zero_restart_adopted),
        "allow_recreate_used": bool(allow_recreate and adoption.would_recreate),
        "unmanaged_accepted": list(adoption.unmanaged_or_orphaned),
        "rollback_history": prev_history,
    }
    written_state = save_v3_state(fleet_root, state)

    return MigrationResult(
        ok=True,
        box_name=box_name,
        endpoint=normalized_url,
        engine=ENGINE_BAYD,
        migrated_at=migrated_at,
        manifest_id=active_manifest.manifest_id,
        adoption_report=adoption,
        apply_result=apply_resp,
        receipt_verified=True,
        receipt_path=receipt_path_str,
        state_path=str(written_state),
        warnings=tuple(warnings),
    )


def rollback_box_to_v2(
    fleet_dir: str | Path,
    box_name: str,
    *,
    reason: str = "",
) -> dict[str, Any]:
    """Revert ``box_name`` back to ``engine = "ansible"`` and verify v2 artifacts.

    Raises ValueError for a box that is not in ``bay.fleet.toml``, before it writes.
    """
    fleet_root = Path(fleet_dir)
    _require_known_box(fleet_root, box_name)
    state = load_v3_state(fleet_root)
    existing = state["boxes"].get(box_name)
    existing_map = existing if isinstance(existing, Mapping) else {}
    previous_engine = str(existing_map.get("engine") or ENGINE_ANSIBLE)

    rolled_back_at = _now_rfc3339()
    history = list(existing_map.get("rollback_history") or ())
    history.append(
        {
            "rolled_back_at": rolled_back_at,
            "from_engine": previous_engine,
            "to_engine": ENGINE_ANSIBLE,
            "reason": reason,
        }
    )

    state["boxes"][box_name] = {
        **{k: v for k, v in existing_map.items() if k != "rollback_history"},
        "engine": ENGINE_ANSIBLE,
        "rolled_back_at": rolled_back_at,
        "rollback_reason": reason,
        "rollback_history": history,
    }
    written_state = save_v3_state(fleet_root, state)

    # Verify v2 artifacts remain intact for the next `bay up`
    fleet_toml_present = (fleet_root / FLEET_FILE).is_file()
    services_yml_present = (fleet_root / GENERATED_SERVICES).is_file()

    lockfiles_checked = 0
    invalid_lockfiles: list[str] = []
    projects_dir = fleet_root / "projects"
    if projects_dir.is_dir():
        for lock_path in sorted(projects_dir.glob("*/bay.lock")):
            lockfiles_checked += 1
            try:
                parsed = json.loads(lock_path.read_text(encoding="utf-8"))
                if not isinstance(parsed, Mapping):
                    invalid_lockfiles.append(str(lock_path.relative_to(fleet_root)))
            except (OSError, ValueError):
                invalid_lockfiles.append(str(lock_path.relative_to(fleet_root)))

    lockfiles_valid = len(invalid_lockfiles) == 0
    v2_artifacts_intact = fleet_toml_present and lockfiles_valid

    return {
        "ok": v2_artifacts_intact,
        "box_name": box_name,
        "previous_engine": previous_engine,
        "engine": ENGINE_ANSIBLE,
        "rolled_back_at": rolled_back_at,
        "reason": reason,
        "state_path": str(written_state),
        "v2_artifacts_intact": v2_artifacts_intact,
        "fleet_toml_present": fleet_toml_present,
        "services_yml_present": services_yml_present,
        "lockfiles_checked": lockfiles_checked,
        "lockfiles_valid": lockfiles_valid,
        "invalid_lockfiles": invalid_lockfiles,
        "next_steps": [
            (
                f"Optional: set `bayd_enabled: false` for '{box_name}' and run "
                "`bay deploy --tags bayd` to stop bayd.service cleanly without touching containers."
            ),
            "Run `bay up` as usual — Bay will deploy this box via the v2 Ansible path.",
        ],
    }


def migration_status(
    fleet_dir: str | Path,
    *,
    env: str | None = None,
) -> dict[str, Any]:
    """Summarize the v2/v3 engine status of every box in the fleet."""
    fleet_root = Path(fleet_dir)
    fleet_doc = _load_fleet_toml(fleet_root)
    fleet_name = str(fleet_doc.get("name") or fleet_root.name)
    state = load_v3_state(fleet_root)
    pub_keys = load_public_keys(fleet_root)
    raw_boxes = fleet_doc.get("boxes")
    all_boxes: dict[str, Mapping[str, Any]] = (
        {str(k): v for k, v in raw_boxes.items() if isinstance(v, Mapping)}
        if isinstance(raw_boxes, Mapping)
        else {}
    )

    state_boxes = state.get("boxes", {})
    key_boxes = pub_keys.get("boxes", {})
    rows: list[dict[str, Any]] = []
    for bname in sorted(all_boxes):
        bcfg = all_boxes[bname]
        b_env = str(bcfg.get("env") or "production")
        if env and b_env != env:
            continue
        st = state_boxes.get(bname) if isinstance(state_boxes, Mapping) else None
        st_map = st if isinstance(st, Mapping) else {}
        eng = ENGINE_BAYD if st_map.get("engine") == ENGINE_BAYD else ENGINE_ANSIBLE
        rows.append(
            {
                "box_name": bname,
                "env": b_env,
                "engine": eng,
                "endpoint": st_map.get("endpoint"),
                "migrated_at": st_map.get("migrated_at"),
                "rolled_back_at": st_map.get("rolled_back_at"),
                "has_box_key": bname in key_boxes,
            }
        )

    v3_count = sum(1 for r in rows if r["engine"] == ENGINE_BAYD)
    v2_count = len(rows) - v3_count
    return {
        "ok": True,
        "fleet_dir": str(fleet_root),
        "fleet_name": fleet_name,
        "has_signing_key": bool(
            pub_keys.get("signing_public_key_b64") or pub_keys.get("authorized_signers")
        ),
        "total_boxes": len(rows),
        "v2_count": v2_count,
        "v3_count": v3_count,
        "boxes": rows,
    }
