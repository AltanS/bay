"""Bay v3 direct-to-box control plane orchestrator.

Compiles ``bay.fleet.toml`` + ``bay.toml`` + secrets directly into Ed25519-signed,
per-box X25519+AES-256-GCM encrypted :class:`bay_spec.models.HostManifest` objects
and fans out ``/v1/plan``, ``/v1/apply``, ``/v1/status``, ``/v1/rollback``,
``/v1/forensics``, ``/v1/logs``, and ``/metrics`` concurrently across boxes via
:class:`concurrent.futures.ThreadPoolExecutor`.

Also provides declarative Headscale ACL compilation/bidirectional auditing and
v3 fleet/box key initialization and dual-window secret rotation.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import secrets as py_secrets
import socket
import subprocess
import threading
import tomllib
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from bay_cli.errors import BayError, ErrorCode
from bay_cli.v3_client import (
    DEFAULT_BAYD_PORT,
    AutoFallbackClient,
    BaydClient,
    BaydClientError,
    SshBridgeClient,
    StreamCallback,
    parse_prometheus_metrics,
)
from bay_reconcile.models import healthcheck_to_sdk
from bay_spec.acl import audit_acl_bidirectional, compile_headscale_acl
from bay_spec.compiler import compile_box_manifest
from bay_spec.models import HostManifest, PolicySpec
from bay_spec.secrets import (
    DualWindowRotation,
    encrypt_secrets_for_box,
    generate_box_keypair,
)
from bay_spec.signing import generate_signing_keypair

KEYS_PUBLIC_FILE = "bay.v3.keys.json"
KEYS_PRIVATE_DIR = ".bay-keys"
SIGNING_KEY_FILE = "signing.key"
SIGNING_ED25519_KEY_FILE = "signing.ed25519.key"
SIGNERS_SUBDIR = "signers"
_SAFE_SIGNER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

ClientFactory = Callable[[str, Mapping[str, Any]], Any]


def _now_rfc3339() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_text(path: Path, text: str, *, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _ensure_gitignore_entry(fleet_dir: Path, entry: str) -> bool:
    gitignore = fleet_dir / ".gitignore"
    existing_lines: list[str] = []
    if gitignore.is_file():
        existing_lines = gitignore.read_text(encoding="utf-8").splitlines()
    normalized = {line.strip().rstrip("/") for line in existing_lines if line.strip()}
    if entry.strip().rstrip("/") in normalized:
        return False
    suffix = "\n" if existing_lines and not existing_lines[-1].endswith("\n") else ""
    new_text = "\n".join(existing_lines) + (suffix if existing_lines else "") + f"{entry}\n"
    _atomic_write_text(gitignore, new_text, mode=0o644)
    return True


def _git_short_commit(repo_dir: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--short=12", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ""


def load_fleet_doc(fleet_dir: Path) -> dict[str, Any]:
    """Read ``bay.fleet.toml`` from ``fleet_dir``."""
    fleet_file = fleet_dir / "bay.fleet.toml"
    if not fleet_file.is_file():
        raise BayError(
            f"bay.fleet.toml not found in {fleet_dir}",
            code=ErrorCode.NOT_FOUND,
            hint="Pass --fleet <dir> pointing to a Bay fleet directory.",
        )
    try:
        parsed = tomllib.loads(fleet_file.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise BayError(f"failed to parse {fleet_file}: {exc}", code=ErrorCode.CONFIG_ERROR) from exc
    if not isinstance(parsed, dict):
        raise BayError(f"{fleet_file} must decode to a table", code=ErrorCode.CONFIG_ERROR)
    return parsed


def load_v3_keys(fleet_dir: Path) -> dict[str, Any]:
    """Load public key metadata from ``bay.v3.keys.json`` if present."""
    path = fleet_dir / KEYS_PUBLIC_FILE
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BayError(f"invalid {KEYS_PUBLIC_FILE}: {exc}", code=ErrorCode.CONFIG_ERROR) from exc
    return dict(raw) if isinstance(raw, dict) else {}


def _validate_signer_name(signer_name: str) -> str:
    name = signer_name.strip()
    if not name or ".." in name or not _SAFE_SIGNER_NAME_RE.match(name):
        raise BayError(
            f"invalid signer name {signer_name!r} "
            "(must start with alphanumeric and use only [A-Za-z0-9._-])",
            code=ErrorCode.VALIDATION_ERROR,
        )
    return name


def _extract_authorized_signers(pub_doc: Mapping[str, Any]) -> dict[str, str]:
    raw = pub_doc.get("authorized_signers")
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, str] = {}
    for k, v in raw.items():
        name = str(k).strip()
        if not name:
            continue
        if isinstance(v, str) and v.strip():
            out[name] = v.strip()
        elif isinstance(v, Mapping) and isinstance(v.get("public_key_b64"), str):
            pub = v["public_key_b64"].strip()
            if pub:
                out[name] = pub
    return out


def _read_ed25519_private_key_file(
    key_path: Path,
    *,
    default_key_id: str = "",
) -> tuple[str, str] | None:
    if not key_path.is_file():
        return None
    text = key_path.read_text(encoding="utf-8").strip()
    if not text:
        return None
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
        except ValueError:
            return None
        if not isinstance(parsed, Mapping):
            return None
        priv = str(parsed.get("private_key_b64") or "").strip()
        key_id = str(parsed.get("key_id") or default_key_id).strip()
        return (priv, key_id) if priv else None
    return text, default_key_id


def load_signing_private_key(fleet_dir: Path) -> str | None:
    """Read the Ed25519 fleet signing private key from ``.bay-keys/signing.key`` if present."""
    key_path = fleet_dir / KEYS_PRIVATE_DIR / SIGNING_KEY_FILE
    if not key_path.is_file():
        return None
    val = key_path.read_text(encoding="utf-8").strip()
    return val or None


def load_local_signing_key(
    fleet_dir: Path | str,
    signer_name: str | None = None,
) -> tuple[str, str] | None:
    """Load the local Ed25519 signing private key and its key ID.

    Lookup order:
    1. ``.bay-keys/signers/<signer_name or hostname>.ed25519.key``
    2. ``.bay-keys/signing.ed25519.key``
    3. Legacy ``.bay-keys/signing.key``
    """
    root = Path(fleet_dir)
    priv_dir = root / KEYS_PRIVATE_DIR
    signers_dir = priv_dir / SIGNERS_SUBDIR

    candidates: list[str] = []
    if signer_name is not None and signer_name.strip():
        candidates.append(signer_name.strip())
    else:
        hostname = socket.gethostname().strip()
        if hostname:
            candidates.append(hostname)
            short_host = hostname.split(".")[0]
            if short_host and short_host not in candidates:
                candidates.append(short_host)

    for candidate in candidates:
        if ".." in candidate or "/" in candidate or "\\" in candidate:
            continue
        signer_key_file = signers_dir / f"{candidate}.ed25519.key"
        loaded = _read_ed25519_private_key_file(signer_key_file, default_key_id=candidate)
        if loaded is not None:
            return loaded

    pub_doc = load_v3_keys(root)
    fallback_key_id = str(pub_doc.get("signing_key_id") or "")

    ed25519_key_file = priv_dir / SIGNING_ED25519_KEY_FILE
    loaded = _read_ed25519_private_key_file(ed25519_key_file, default_key_id=fallback_key_id)
    if loaded is not None:
        return loaded

    legacy_key_file = priv_dir / SIGNING_KEY_FILE
    return _read_ed25519_private_key_file(legacy_key_file, default_key_id=fallback_key_id)


def add_signer_key(
    fleet_dir: Path | str,
    signer_name: str,
    *,
    public_key_b64: str | None = None,
    generate: bool = False,
) -> dict[str, Any]:
    """Register a per-operator Ed25519 public key in ``bay.v3.keys.json``.

    When ``generate=True``, creates an Ed25519 keypair and stores the private key
    under ``<fleet_dir>/.bay-keys/signers/<signer_name>.ed25519.key`` (mode ``0600``).
    Always ensures ``.bay-keys/`` is listed in ``<fleet_dir>/.gitignore``.
    """
    name = _validate_signer_name(signer_name)
    pub_arg = public_key_b64.strip() if isinstance(public_key_b64, str) else ""
    if generate and pub_arg:
        raise BayError(
            "specify either public_key_b64 or generate=True, not both",
            code=ErrorCode.VALIDATION_ERROR,
        )
    if not generate and not pub_arg:
        raise BayError(
            "either --pub <base64-public-key> or --generate is required",
            code=ErrorCode.VALIDATION_ERROR,
        )

    root = Path(fleet_dir)
    root.mkdir(parents=True, exist_ok=True)
    gitignore_updated = _ensure_gitignore_entry(root, f"{KEYS_PRIVATE_DIR}/")
    now = _now_rfc3339()

    private_key_path: str | None = None
    if generate:
        pub_b64, priv_b64 = generate_signing_keypair()
        private_dir = root / KEYS_PRIVATE_DIR
        private_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(private_dir, 0o700)
        inner_gitignore = private_dir / ".gitignore"
        if not inner_gitignore.is_file():
            _atomic_write_text(inner_gitignore, "*\n", mode=0o600)
        signers_dir = private_dir / SIGNERS_SUBDIR
        signers_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(signers_dir, 0o700)
        key_file = signers_dir / f"{name}.ed25519.key"
        _atomic_write_text(
            key_file,
            json.dumps(
                {
                    "alg": "ed25519",
                    "created_at": now,
                    "key_id": name,
                    "private_key_b64": priv_b64,
                    "public_key_b64": pub_b64,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
            mode=0o600,
        )
        private_key_path = str(key_file)
    else:
        pub_b64 = pub_arg
        try:
            raw_pub = base64.b64decode(pub_b64.encode("ascii"), validate=True)
            if len(raw_pub) != 32:
                raise ValueError("Ed25519 public key must be 32 bytes")
            Ed25519PublicKey.from_public_bytes(raw_pub)
        except (ValueError, binascii.Error, UnicodeEncodeError) as exc:
            raise BayError(
                f"invalid Ed25519 public key for signer {name!r}: {exc}",
                code=ErrorCode.VALIDATION_ERROR,
            ) from exc

    existing_pub = load_v3_keys(root)
    authorized_signers = _extract_authorized_signers(existing_pub)
    existed = name in authorized_signers
    authorized_signers[name] = pub_b64

    pub_doc: dict[str, Any] = dict(existing_pub)
    pub_doc.setdefault("schema_version", 3)
    pub_doc["updated_at"] = now
    pub_doc.setdefault("signing_key_id", "")
    pub_doc.setdefault("signing_public_key_b64", "")
    pub_doc.setdefault("boxes", {})
    pub_doc["authorized_signers"] = dict(sorted(authorized_signers.items()))

    pub_path = root / KEYS_PUBLIC_FILE
    _atomic_write_text(
        pub_path,
        json.dumps(pub_doc, indent=2, sort_keys=True) + "\n",
        mode=0o644,
    )

    return {
        "ok": True,
        "fleet_dir": str(root),
        "signer": name,
        "public_key_b64": pub_b64,
        "generated": bool(generate),
        "replaced": existed,
        "private_key_path": private_key_path,
        "public_keys_path": str(pub_path),
        "gitignore_updated": gitignore_updated,
        "authorized_signers": dict(sorted(authorized_signers.items())),
    }


def revoke_signer_key(fleet_dir: Path | str, signer_name: str) -> dict[str, Any]:
    """Remove ``signer_name`` from ``authorized_signers`` in ``bay.v3.keys.json``."""
    name = _validate_signer_name(signer_name)
    root = Path(fleet_dir)
    existing_pub = load_v3_keys(root)
    authorized_signers = _extract_authorized_signers(existing_pub)
    if name not in authorized_signers:
        raise BayError(
            f"signer {name!r} not found in authorized_signers",
            code=ErrorCode.NOT_FOUND,
        )

    removed_pub = authorized_signers.pop(name)
    pub_doc: dict[str, Any] = dict(existing_pub)
    pub_doc.setdefault("schema_version", 3)
    pub_doc["updated_at"] = _now_rfc3339()
    pub_doc.setdefault("signing_key_id", "")
    pub_doc.setdefault("signing_public_key_b64", "")
    pub_doc.setdefault("boxes", {})
    pub_doc["authorized_signers"] = dict(sorted(authorized_signers.items()))

    pub_path = root / KEYS_PUBLIC_FILE
    _atomic_write_text(
        pub_path,
        json.dumps(pub_doc, indent=2, sort_keys=True) + "\n",
        mode=0o644,
    )

    return {
        "ok": True,
        "fleet_dir": str(root),
        "revoked_signer": name,
        "revoked_public_key_b64": removed_pub,
        "remaining_signers": sorted(authorized_signers.keys()),
        "authorized_signers": dict(sorted(authorized_signers.items())),
        "public_keys_path": str(pub_path),
    }


def list_signer_keys(fleet_dir: Path | str) -> dict[str, Any]:
    """List all authorized operator signers and legacy signing key status for a fleet."""
    root = Path(fleet_dir)
    pub_doc = load_v3_keys(root)
    authorized_signers = _extract_authorized_signers(pub_doc)
    priv_dir = root / KEYS_PRIVATE_DIR
    signers_dir = priv_dir / SIGNERS_SUBDIR

    signers_detail = [
        {
            "name": name,
            "public_key_b64": pub_b64,
            "has_local_private_key": (signers_dir / f"{name}.ed25519.key").is_file(),
        }
        for name, pub_b64 in sorted(authorized_signers.items())
    ]

    return {
        "ok": True,
        "fleet_dir": str(root),
        "public_keys_path": str(root / KEYS_PUBLIC_FILE),
        "authorized_signers": dict(sorted(authorized_signers.items())),
        "signers": signers_detail,
        "legacy_signing_key_id": str(pub_doc.get("signing_key_id") or ""),
        "legacy_signing_public_key_b64": str(pub_doc.get("signing_public_key_b64") or ""),
        "has_legacy_private_key": (
            (priv_dir / SIGNING_ED25519_KEY_FILE).is_file()
            or (priv_dir / SIGNING_KEY_FILE).is_file()
        ),
    }


def init_v3_keys(
    fleet_dir: Path | str,
    boxes: Sequence[str] | None = None,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Generate Ed25519 fleet signing keys & per-box X25519 keypairs.

    Private keys are stored in gitignored ``<fleet_dir>/.bay-keys/`` with mode
    ``0600`` (directory mode ``0700``). Public keys are written to
    ``<fleet_dir>/bay.v3.keys.json``.
    """
    root = Path(fleet_dir)
    root.mkdir(parents=True, exist_ok=True)
    private_dir = root / KEYS_PRIVATE_DIR
    private_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(private_dir, 0o700)
    gitignore_updated = _ensure_gitignore_entry(root, f"{KEYS_PRIVATE_DIR}/")

    box_list: list[str]
    if boxes is not None:
        box_list = sorted({str(b).strip() for b in boxes if str(b).strip()})
    else:
        fleet_file = root / "bay.fleet.toml"
        if fleet_file.is_file():
            doc = load_fleet_doc(root)
            raw_boxes = doc.get("boxes")
            box_list = sorted(raw_boxes.keys()) if isinstance(raw_boxes, Mapping) else []
        else:
            box_list = []

    existing_pub = load_v3_keys(root)
    now = _now_rfc3339()

    signing_key_path = private_dir / SIGNING_KEY_FILE
    if force or not signing_key_path.is_file() or not existing_pub.get("signing_public_key_b64"):
        sign_pub, sign_priv = generate_signing_keypair()
        _atomic_write_text(signing_key_path, sign_priv + "\n", mode=0o600)
        key_id = f"fleet-{hashlib.sha256(sign_pub.encode('ascii')).hexdigest()[:12]}"
        created_signing = True
    else:
        sign_pub = str(existing_pub["signing_public_key_b64"])
        key_id = str(
            existing_pub.get("signing_key_id")
            or f"fleet-{hashlib.sha256(sign_pub.encode('ascii')).hexdigest()[:12]}"
        )
        created_signing = False

    existing_box_pubs = existing_pub.get("boxes")
    box_pub_map: dict[str, dict[str, Any]] = (
        {str(k): dict(v) for k, v in existing_box_pubs.items() if isinstance(v, Mapping)}
        if isinstance(existing_box_pubs, Mapping)
        else {}
    )
    created_boxes: list[str] = []
    for box_name in box_list:
        box_priv_path = private_dir / f"box-{box_name}.key"
        if force or not box_priv_path.is_file() or box_name not in box_pub_map:
            bpub, bpriv = generate_box_keypair()
            _atomic_write_text(box_priv_path, bpriv + "\n", mode=0o600)
            box_pub_map[box_name] = {
                "public_key_b64": bpub,
                "key_id": f"box-{box_name}-{hashlib.sha256(bpub.encode('ascii')).hexdigest()[:10]}",
                "created_at": now,
            }
            created_boxes.append(box_name)

    existing_authorized_signers = _extract_authorized_signers(existing_pub)
    public_doc: dict[str, Any] = {
        "schema_version": 3,
        "updated_at": now,
        "signing_key_id": key_id,
        "signing_public_key_b64": sign_pub,
        "authorized_signers": dict(sorted(existing_authorized_signers.items())),
        "boxes": dict(sorted(box_pub_map.items())),
    }
    pub_path = root / KEYS_PUBLIC_FILE
    _atomic_write_text(
        pub_path,
        json.dumps(public_doc, indent=2, sort_keys=True) + "\n",
        mode=0o644,
    )

    return {
        "ok": True,
        "fleet_dir": str(root),
        "public_keys_path": str(pub_path),
        "private_keys_dir": str(private_dir),
        "gitignore_updated": gitignore_updated,
        "signing_key_id": key_id,
        "signing_public_key_b64": sign_pub,
        "signing_key_created": created_signing,
        "boxes": sorted(box_pub_map.keys()),
        "boxes_created": created_boxes,
    }


def rotate_box_secret(
    fleet_dir: Path | str,
    box_name: str,
    *,
    secret_name: str | None = None,
    new_value: str | None = None,
    current_value: str | None = None,
    window_seconds: int = 3600,
    secrets_to_reseal: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Rotate a box's X25519 keypair or a named secret with a dual-window grace period."""
    if not box_name.strip():
        raise BayError("box_name must be non-empty", code=ErrorCode.VALIDATION_ERROR)
    root = Path(fleet_dir)
    private_dir = root / KEYS_PRIVATE_DIR
    private_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(private_dir, 0o700)
    _ensure_gitignore_entry(root, f"{KEYS_PRIVATE_DIR}/")

    pub_doc = load_v3_keys(root)
    now = _now_rfc3339()

    # Mode 1: Named application/daemon secret dual-window rotation
    if secret_name:
        rotated_val = new_value or py_secrets.token_urlsafe(32)
        if current_value:
            rotation = DualWindowRotation(active=current_value).rotate(
                rotated_val, window_seconds=window_seconds
            )
        else:
            rotation = DualWindowRotation(active=rotated_val)
        rotation_meta: dict[str, Any] = {
            "ok": True,
            "mode": "dual_window_secret",
            "box": box_name,
            "secret_name": secret_name,
            "rotated_at": now,
            "expires_at": rotation.expires_at,
            "has_previous": rotation.previous is not None,
        }
        box_entry = (pub_doc.get("boxes") or {}).get(box_name)
        if isinstance(box_entry, Mapping) and box_entry.get("public_key_b64"):
            payload_to_seal = {secret_name: rotation.active}
            if rotation.previous:
                payload_to_seal[f"{secret_name}_PREVIOUS"] = rotation.previous
            if rotation.expires_at:
                payload_to_seal[f"{secret_name}_PREVIOUS_EXPIRES_AT"] = rotation.expires_at
            rotation_meta["sealed_envelope"] = encrypt_secrets_for_box(
                payload_to_seal,
                str(box_entry["public_key_b64"]),
                box_name,
            )
        return rotation_meta

    # Mode 2: Box X25519 keypair rotation (keeps previous key metadata during transition)
    boxes_map = pub_doc.get("boxes")
    if not isinstance(boxes_map, dict):
        boxes_map = {}
    prev_entry = boxes_map.get(box_name) if isinstance(boxes_map.get(box_name), Mapping) else None

    new_pub, new_priv = generate_box_keypair()
    new_key_id = f"box-{box_name}-{hashlib.sha256(new_pub.encode('ascii')).hexdigest()[:10]}"
    priv_path = private_dir / f"box-{box_name}.key"
    if priv_path.is_file():
        prev_priv_path = private_dir / f"box-{box_name}.previous.key"
        _atomic_write_text(prev_priv_path, priv_path.read_text(encoding="utf-8"), mode=0o600)
    _atomic_write_text(priv_path, new_priv + "\n", mode=0o600)

    new_box_entry: dict[str, Any] = {
        "public_key_b64": new_pub,
        "key_id": new_key_id,
        "rotated_at": now,
    }
    if prev_entry and prev_entry.get("public_key_b64"):
        new_box_entry["previous_public_key_b64"] = str(prev_entry["public_key_b64"])
        new_box_entry["previous_key_id"] = str(prev_entry.get("key_id") or "")
    boxes_map[box_name] = new_box_entry

    pub_doc["schema_version"] = 3
    pub_doc["updated_at"] = now
    pub_doc["boxes"] = dict(sorted(boxes_map.items()))
    pub_path = root / KEYS_PUBLIC_FILE
    _atomic_write_text(pub_path, json.dumps(pub_doc, indent=2, sort_keys=True) + "\n", mode=0o644)

    result: dict[str, Any] = {
        "ok": True,
        "mode": "box_keypair",
        "box": box_name,
        "key_id": new_key_id,
        "public_key_b64": new_pub,
        "private_key_path": str(priv_path),
        "rotated_at": now,
    }
    if secrets_to_reseal:
        result["resealed_envelope"] = encrypt_secrets_for_box(
            secrets_to_reseal, new_pub, box_name
        )
    return result


# ── Project & fleet compilation ─────────────────────────────────────────────


def _load_local_secrets(fleet_dir: Path, env: str) -> dict[str, dict[str, str]]:
    """Optionally load local unversioned secrets from ``.bay-secrets.<env>.json``."""
    candidate = fleet_dir / f".bay-secrets.{env}.json"
    if not candidate.is_file():
        return {}
    try:
        raw = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, dict[str, str]] = {}
    for svc, vals in raw.items():
        if isinstance(vals, Mapping):
            out[str(svc)] = {str(k): str(v) for k, v in vals.items()}
    return out


def _read_vault_secrets_map(fleet_dir: Path, env: str) -> dict[str, str]:
    """Read ``secrets:`` mapping from ``group_vars/<env>/secrets.yml`` (decrypting if vaulted)."""
    secrets_file = fleet_dir / "group_vars" / env / "secrets.yml"
    if not secrets_file.is_file():
        return {}
    try:
        raw_text = secrets_file.read_text(encoding="utf-8")
    except OSError:
        return {}

    yaml_text = raw_text
    if raw_text.lstrip().startswith("$ANSIBLE_VAULT"):
        vault_pass = fleet_dir / ".vault_pass"
        if not vault_pass.is_file():
            return {}
        try:
            from bay_cli import ansible as _ansible

            vault_bin = _ansible.tool("ansible-vault")
            proc = subprocess.run(
                [vault_bin, "view", "--vault-password-file", str(vault_pass), str(secrets_file)],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
            if proc.returncode != 0:
                return {}
            yaml_text = proc.stdout
        except (OSError, subprocess.SubprocessError):
            return {}

    try:
        from ruamel.yaml import YAML

        parsed = YAML(typ="safe").load(yaml_text)
    except Exception:  # noqa: BLE001 - malformed vault YAML falls back cleanly
        return {}
    if not isinstance(parsed, Mapping):
        return {}
    raw_secrets = parsed.get("secrets")
    if not isinstance(raw_secrets, Mapping):
        return {}
    return {str(k): str(v) for k, v in raw_secrets.items() if v is not None}


def _extract_vault_secrets_for_projects(
    fleet_dir: Path,
    env: str,
    project_docs: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, str]]:
    """Map declared ``secrets`` / ``fleet_secrets`` from ``bay.toml`` to Ansible Vault values."""
    vault_map = _read_vault_secrets_map(fleet_dir, env)
    if not vault_map:
        return {}

    def _collect(
        svc_name: str,
        prefix: str,
        level: Mapping[str, Any],
        target: dict[str, dict[str, str]],
    ) -> None:
        resolved: dict[str, str] = {}
        raw_sec = level.get("secrets")
        if isinstance(raw_sec, Sequence) and not isinstance(raw_sec, str | bytes):
            for key in raw_sec:
                k = str(key)
                prefixed = f"{prefix}_{k}"
                if prefixed in vault_map:
                    resolved[k] = vault_map[prefixed]
                elif k in vault_map:
                    resolved[k] = vault_map[k]
        raw_fleet = level.get("fleet_secrets")
        if isinstance(raw_fleet, Sequence) and not isinstance(raw_fleet, str | bytes):
            for key in raw_fleet:
                k = str(key)
                if k in vault_map:
                    resolved[k] = vault_map[k]
        elif isinstance(raw_fleet, Mapping):
            for env_var, vault_key in raw_fleet.items():
                vk = str(vault_key)
                if vk in vault_map:
                    resolved[str(env_var)] = vault_map[vk]
        if resolved:
            target.setdefault(svc_name, {}).update(resolved)

    out: dict[str, dict[str, str]] = {}
    for doc in project_docs:
        pname = str(doc.get("name") or "")
        if not pname:
            continue
        prefix = re.sub(r"[^A-Za-z0-9]+", "_", pname).upper()
        _collect(pname, prefix, doc, out)
        deploy_map = doc.get("deploy")
        if isinstance(deploy_map, Mapping) and isinstance(deploy_map.get(env), Mapping):
            _collect(pname, prefix, deploy_map[env], out)
        services_map = doc.get("services")
        if isinstance(services_map, Mapping):
            for sub_name, sub_cfg in services_map.items():
                if isinstance(sub_cfg, Mapping):
                    _collect(f"{pname}-{sub_name}", prefix, sub_cfg, out)
    return out


def _load_v3_state_endpoints(fleet_dir: Path) -> dict[str, str]:
    """Read migrated box ``endpoint`` URLs from ``bay.v3.state.json`` if present."""
    state_file = fleet_dir / "bay.v3.state.json"
    if not state_file.is_file():
        return {}
    try:
        raw = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, Mapping):
        return {}
    boxes = raw.get("boxes")
    if not isinstance(boxes, Mapping):
        return {}
    out: dict[str, str] = {}
    for bname, entry in boxes.items():
        if isinstance(entry, Mapping):
            ep = str(entry.get("endpoint") or "").strip()
            if ep:
                out[str(bname)] = ep
    return out


def _normalize_health(raw_health: Any, port: int) -> tuple[str, dict[str, Any] | None]:
    if isinstance(raw_health, Mapping):
        return "", healthcheck_to_sdk(raw_health)
    if isinstance(raw_health, str):
        path = raw_health.strip()
        if not path or path.lower() == "none":
            return "", None
        return path, healthcheck_to_sdk(
            {
                "test": [
                    "CMD-SHELL",
                    f"curl -fsS http://127.0.0.1:{port}{path} >/dev/null || exit 1",
                ],
                "interval": "30s",
                "timeout": "5s",
                "retries": 3,
            }
        )
    return "", None


def _discover_project_tomls(fleet_dir: Path) -> list[tuple[Path, dict[str, Any]]]:
    projects_root = fleet_dir / "projects"
    if not projects_root.is_dir():
        return []
    found: list[tuple[Path, dict[str, Any]]] = []
    for child in sorted(projects_root.iterdir()):
        toml_file = child / "bay.toml"
        if child.is_dir() and toml_file.is_file():
            try:
                parsed = tomllib.loads(toml_file.read_text(encoding="utf-8"))
            except (OSError, tomllib.TOMLDecodeError) as exc:
                raise BayError(
                    f"failed to parse {toml_file}: {exc}", code=ErrorCode.CONFIG_ERROR
                ) from exc
            if isinstance(parsed, dict):
                found.append((toml_file, parsed))
    return found


def _parse_policy(fleet_doc: Mapping[str, Any]) -> PolicySpec:
    raw = fleet_doc.get("policy")
    if isinstance(raw, Mapping):
        return PolicySpec.from_dict(raw)
    return PolicySpec()


def _project_dict_from_bay_toml(
    doc: Mapping[str, Any],
    *,
    env: str,
    default_box: str,
    env_boxes: Sequence[str],
    default_domain: str,
) -> list[dict[str, Any]]:
    """Convert one parsed ``bay.toml`` into project dicts for ``compile_box_manifest``."""
    deploy_map = doc.get("deploy")
    if not isinstance(deploy_map, Mapping) or env not in deploy_map:
        return []
    deploy_env = deploy_map[env]
    if not isinstance(deploy_env, Mapping):
        return []

    name = str(doc["name"])
    raw_boxes = deploy_env.get("boxes") or doc.get("boxes")
    target_boxes: list[str]
    if isinstance(raw_boxes, list | tuple) and raw_boxes:
        target_boxes = [str(b) for b in raw_boxes]
    elif deploy_env.get("box"):
        target_boxes = [str(deploy_env["box"])]
    elif default_box and default_box in env_boxes:
        target_boxes = [default_box]
    elif env_boxes:
        target_boxes = [env_boxes[0]]
    else:
        target_boxes = [default_box] if default_box else []

    image = str(deploy_env.get("image") or doc.get("image") or f"{name}:latest")
    port = int(deploy_env.get("port") or doc.get("port") or 8080)
    replicas = int(deploy_env.get("replicas") or doc.get("replicas") or 1)
    domain = str(deploy_env.get("domain") or "").strip()
    raw_dep_access = deploy_env.get("access")
    access_raw = raw_dep_access if isinstance(raw_dep_access, Mapping) else doc.get("access")
    access_mode = "public"
    if isinstance(access_raw, Mapping):
        mode = str(access_raw.get("mode") or "public")
        access_mode = mode if mode in ("public", "vpn", "tailnet") else "public"
    if not domain and access_mode != "internal" and default_domain:
        domain = f"{name}.{default_domain}"

    health_path, healthcheck = _normalize_health(
        deploy_env.get("health") if "health" in deploy_env else doc.get("health"),
        port,
    )

    merged_inline_env: dict[str, str] = {}
    if isinstance(doc.get("env"), Mapping):
        merged_inline_env.update({str(k): str(v) for k, v in doc["env"].items()})
    if isinstance(deploy_env.get("env"), Mapping):
        merged_inline_env.update({str(k): str(v) for k, v in deploy_env["env"].items()})

    volumes: list[str] = []
    for mount in doc.get("mounts") or ():
        if isinstance(mount, Mapping) and mount.get("volume") and mount.get("path"):
            volumes.append(f"{mount['volume']}:{mount['path']}")

    jobs_out: list[dict[str, Any]] = []
    for raw_job in doc.get("jobs") or ():
        if isinstance(raw_job, Mapping):
            cmd = raw_job.get("command")
            cmd_str = " ".join(str(x) for x in cmd) if isinstance(cmd, list) else str(cmd or "")
            jobs_out.append(
                {
                    "name": f"{name}-{raw_job['name']}",
                    "schedule": str(raw_job["schedule"]),
                    "command": cmd_str,
                    "container": name,
                    "timeout_seconds": int(raw_job.get("timeout", 3600)),
                }
            )

    build_target: dict[str, Any] | None = None
    raw_build = doc.get("build")
    if isinstance(raw_build, Mapping):
        build_target = {
            "repo": str(raw_build.get("repo") or name),
            "branch": str(deploy_env.get("branch") or "main"),
            "strategy": str(raw_build.get("strategy") or "dockerfile"),
            "dockerfile": str(raw_build.get("dockerfile") or "Dockerfile"),
            "context": str(raw_build.get("context") or "."),
            "track": str(deploy_env.get("track") or "branch"),
            "zero_downtime": bool(
                deploy_env.get("zero_downtime", doc.get("zero_downtime", True))
            ),
        }

    main_project: dict[str, Any] = {
        "name": name,
        "image": image,
        "type": "service",
        "boxes": target_boxes,
        "replicas": replicas,
        "port": port,
        "domain": domain if access_mode != "internal" else "",
        "access": access_mode,
        "health_path": health_path,
        "healthcheck": healthcheck,
        "env": merged_inline_env,
        "env_path": f"{name}.env",
        "volumes": volumes,
        "command": deploy_env.get("command") or doc.get("command"),
        "release": deploy_env.get("release") or doc.get("release"),
        "mem_limit": deploy_env.get("memory") or doc.get("memory"),
        "shm_size": deploy_env.get("shm_size") or doc.get("shm_size"),
        "cpus": deploy_env.get("cpus") or doc.get("cpus"),
        "zero_downtime": bool(deploy_env.get("zero_downtime", doc.get("zero_downtime", False))),
        "build": isinstance(raw_build, Mapping),
        "jobs": jobs_out,
    }
    if build_target is not None:
        main_project["build_target"] = build_target

    out = [main_project]

    # Compile sibling [services.<svc>]
    raw_services = doc.get("services")
    if isinstance(raw_services, Mapping):
        raw_deploy_services = deploy_env.get("services")
        deploy_services: Mapping[str, Any] = (
            raw_deploy_services if isinstance(raw_deploy_services, Mapping) else {}
        )
        for svc_key, raw_svc in sorted(raw_services.items()):
            if not isinstance(raw_svc, Mapping):
                continue
            svc_full_name = f"{name}-{svc_key}"
            svc_image = str(raw_svc.get("image") or image)
            svc_port = int(raw_svc.get("port") or port)
            raw_svc_override = deploy_services.get(svc_key)
            svc_override: Mapping[str, Any] = (
                raw_svc_override if isinstance(raw_svc_override, Mapping) else {}
            )
            svc_domain = str(svc_override.get("domain") or raw_svc.get("domain") or "")
            svc_path = str(raw_svc.get("path") or "/")
            if not svc_domain and raw_svc.get("path") and domain:
                svc_domain = domain
            svc_env = dict(merged_inline_env) if raw_svc.get("inherit") else {}
            if isinstance(raw_svc.get("env"), Mapping):
                svc_env.update({str(k): str(v) for k, v in raw_svc["env"].items()})
            svc_hp, svc_hc = _normalize_health(raw_svc.get("health"), svc_port)
            out.append(
                {
                    "name": svc_full_name,
                    "image": svc_image,
                    "type": "service",
                    "boxes": target_boxes,
                    "replicas": int(raw_svc.get("replicas") or 1),
                    "port": svc_port,
                    "domain": svc_domain,
                    "path_prefix": svc_path,
                    "access": access_mode,
                    "health_path": svc_hp,
                    "healthcheck": svc_hc,
                    "env": svc_env,
                    "env_path": f"{svc_full_name}.env",
                    "command": raw_svc.get("command"),
                    "mem_limit": raw_svc.get("memory"),
                    "cpus": raw_svc.get("cpus"),
                    "zero_downtime": bool(raw_svc.get("zero_downtime", False)),
                }
            )

    return out


def _resource_projects_from_fleet(
    fleet_doc: Mapping[str, Any],
    *,
    env_boxes: Sequence[str],
    default_box: str,
) -> list[dict[str, Any]]:
    """Convert ``bay.fleet.toml`` ``[resources.*]`` (incl. Postgres PITR WAL) to project specs."""
    raw_resources = fleet_doc.get("resources")
    if not isinstance(raw_resources, Mapping):
        return []
    out: list[dict[str, Any]] = []
    for res_name, raw_res in sorted(raw_resources.items()):
        if not isinstance(raw_res, Mapping):
            continue
        placed = raw_res.get("box", default_box)
        if isinstance(placed, list | tuple):
            target_boxes = [str(b) for b in placed if str(b) in env_boxes]
        elif isinstance(placed, str) and placed in env_boxes:
            target_boxes = [placed]
        else:
            target_boxes = []
        if not target_boxes:
            continue

        kind = str(raw_res.get("kind") or "container")
        backups: list[dict[str, Any]] = []
        raw_backup = raw_res.get("backup")
        if isinstance(raw_backup, Mapping):
            # pitr_wal_enabled / wal_archive_bucket: unused since bay.toml `pitr`
            # (the backup role ships WAL itself); kept for a bayd on a running box.
            pitr_enabled = bool(raw_backup.get("pitr_wal_enabled", False))
            wal_bucket = str(raw_backup.get("wal_archive_bucket") or "")
            restore_sched = str(raw_backup.get("restore_test_schedule") or "")
            backups.append(
                {
                    "name": f"{res_name}-backup",
                    "kind": str(raw_backup.get("method") or kind),
                    "container": str(res_name),
                    "databases": list(raw_backup.get("databases") or ()),
                    "schedule": str(raw_backup.get("schedule") or "daily"),
                    "pitr_wal_enabled": pitr_enabled,
                    "wal_archive_bucket": wal_bucket,
                    "restore_test_schedule": restore_sched,
                }
            )
        # Also support top-level `[resources.<pg>.pitr]` shorthand
        raw_pitr = raw_res.get("pitr")
        if isinstance(raw_pitr, Mapping) and raw_pitr.get("enabled", True):
            if backups:
                backups[0]["pitr_wal_enabled"] = True
                backups[0]["wal_archive_bucket"] = str(
                    raw_pitr.get("wal_archive_bucket") or raw_pitr.get("bucket") or ""
                )
                backups[0]["restore_test_schedule"] = str(
                    raw_pitr.get("restore_test_schedule") or ""
                )
            else:
                backups.append(
                    {
                        "name": f"{res_name}-pitr",
                        "kind": "pg_dump" if kind == "postgres" else kind,
                        "container": str(res_name),
                        "schedule": "daily",
                        "pitr_wal_enabled": True,
                        "wal_archive_bucket": str(
                            raw_pitr.get("wal_archive_bucket") or raw_pitr.get("bucket") or ""
                        ),
                        "restore_test_schedule": str(
                            raw_pitr.get("restore_test_schedule") or ""
                        ),
                    }
                )

        res_env = {str(k): str(v) for k, v in (raw_res.get("env") or {}).items()}
        if kind == "postgres" and any(b.get("pitr_wal_enabled") for b in backups):
            res_env.setdefault("BAY_PITR_WAL_ENABLED", "1")
            if backups[0].get("wal_archive_bucket"):
                res_env.setdefault("BAY_WAL_ARCHIVE_BUCKET", str(backups[0]["wal_archive_bucket"]))

        out.append(
            {
                "name": str(res_name),
                "image": str(raw_res["image"]),
                "type": "accessory",
                "boxes": target_boxes,
                "port": int(raw_res.get("port") or (5432 if kind == "postgres" else 6379)),
                "command": raw_res.get("command"),
                "mem_limit": raw_res.get("memory"),
                "shm_size": raw_res.get("shm_size"),
                "cpus": raw_res.get("cpus"),
                "network_mode": raw_res.get("network_mode"),
                "volumes": list(raw_res.get("volumes") or ()),
                "env": res_env,
                "env_path": f"{res_name}.env",
                "healthcheck": (
                    healthcheck_to_sdk(raw_res["health"])
                    if isinstance(raw_res.get("health"), Mapping)
                    else None
                ),
                "backups": backups,
            }
        )
    return out


def target_boxes_for_env(
    fleet_doc: Mapping[str, Any],
    env: str,
    *,
    box_filter: str | None = None,
    fleet_dir: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Return ``{box_name: box_cfg}`` for boxes belonging to ``env``.

    When ``fleet_dir`` is supplied and a box omits ``bayd_url`` in
    ``bay.fleet.toml``, any ``endpoint`` recorded by ``bay migrate`` in
    ``bay.v3.state.json`` is inherited automatically.
    """
    raw_boxes = fleet_doc.get("boxes")
    if not isinstance(raw_boxes, Mapping):
        return {}
    state_endpoints = _load_v3_state_endpoints(fleet_dir) if fleet_dir is not None else {}
    selected: dict[str, dict[str, Any]] = {}
    for bname, bcfg in sorted(raw_boxes.items()):
        if not isinstance(bcfg, Mapping):
            continue
        if str(bcfg.get("env") or "") != env:
            continue
        if box_filter and bname != box_filter:
            continue
        entry = dict(bcfg)
        if not entry.get("bayd_url") and str(bname) in state_endpoints:
            entry["bayd_url"] = state_endpoints[str(bname)]
        selected[str(bname)] = entry
    if box_filter and not selected:
        raise BayError(
            f"box {box_filter!r} not found in environment {env!r}",
            code=ErrorCode.NOT_FOUND,
        )
    return selected


def compile_fleet_manifests(
    fleet_dir: Path | str,
    env: str,
    *,
    box: str | None = None,
    project: str | None = None,
    secrets: Mapping[str, Mapping[str, str]] | None = None,
    extra_projects: Sequence[Mapping[str, Any]] = (),
    signing_private_key_b64: str | None = None,
    signer_key_id: str | None = None,
    box_public_keys: Mapping[str, str] | None = None,
    policy: PolicySpec | None = None,
) -> dict[str, HostManifest]:
    """Compile ``bay.fleet.toml`` + ``projects/*/bay.toml`` into signed ``HostManifest`` per box."""
    root = Path(fleet_dir)
    fleet_doc = load_fleet_doc(root)
    fleet_name = str(fleet_doc.get("name") or root.name)
    default_box = str(fleet_doc.get("default_box") or "")
    default_domain = str(fleet_doc.get("default_domain") or "")

    all_env_boxes = target_boxes_for_env(fleet_doc, env, fleet_dir=root)
    selected_boxes = target_boxes_for_env(fleet_doc, env, box_filter=box, fleet_dir=root)
    if not selected_boxes:
        raise BayError(
            f"no boxes configured for environment {env!r} in {root / 'bay.fleet.toml'}",
            code=ErrorCode.NOT_FOUND,
        )

    env_box_names = list(all_env_boxes.keys())
    compiled_projects: list[dict[str, Any]] = []
    discovered_docs: list[Mapping[str, Any]] = []

    # Shared fleet resources (Postgres/Redis/containers)
    if not project:
        compiled_projects.extend(
            _resource_projects_from_fleet(
                fleet_doc, env_boxes=env_box_names, default_box=default_box
            )
        )

    # Discovered projects/<name>/bay.toml
    for _toml_path, proj_doc in _discover_project_tomls(root):
        pname = str(proj_doc.get("name") or "")
        if project and pname != project:
            continue
        discovered_docs.append(proj_doc)
        compiled_projects.extend(
            _project_dict_from_bay_toml(
                proj_doc,
                env=env,
                default_box=default_box,
                env_boxes=env_box_names,
                default_domain=default_domain,
            )
        )

    for extra in extra_projects:
        if project and str(extra.get("name") or "") != project:
            continue
        compiled_projects.append(dict(extra))

    # Resolve keys and secrets
    pub_keys_doc = load_v3_keys(root)
    eff_signing_key = signing_private_key_b64
    eff_key_id = signer_key_id
    if eff_signing_key is None:
        loaded_key = load_local_signing_key(root, signer_name=signer_key_id)
        if loaded_key is not None:
            eff_signing_key, loaded_key_id = loaded_key
            if eff_key_id is None:
                eff_key_id = loaded_key_id
    if eff_key_id is None:
        eff_key_id = str(pub_keys_doc.get("signing_key_id") or "")
    eff_box_pubs: dict[str, str] = {}
    raw_box_pubs = pub_keys_doc.get("boxes")
    if isinstance(raw_box_pubs, Mapping):
        for bname, entry in raw_box_pubs.items():
            if isinstance(entry, Mapping) and entry.get("public_key_b64"):
                eff_box_pubs[str(bname)] = str(entry["public_key_b64"])
    if box_public_keys:
        eff_box_pubs.update({str(k): str(v) for k, v in box_public_keys.items()})

    merged_secrets = _extract_vault_secrets_for_projects(root, env, discovered_docs)
    for svc, kv in _load_local_secrets(root, env).items():
        merged_secrets.setdefault(svc, {}).update(kv)
    if secrets:
        for svc, kv in secrets.items():
            merged_secrets.setdefault(str(svc), {}).update(
                {str(k): str(v) for k, v in kv.items()}
            )

    fleet_commit = _git_short_commit(root)
    eff_policy = policy or _parse_policy(fleet_doc)

    manifests: dict[str, HostManifest] = {}
    for bname in selected_boxes:
        manifests[bname] = compile_box_manifest(
            fleet_name=fleet_name,
            box_name=bname,
            env=env,
            projects=compiled_projects,
            boxes=all_env_boxes,
            secrets=merged_secrets,
            fleet_commit=fleet_commit,
            box_public_key_b64=eff_box_pubs.get(bname),
            signing_private_key_b64=eff_signing_key,
            signer_key_id=eff_key_id,
            policy=eff_policy,
        )
    return manifests


# ── Client resolution ───────────────────────────────────────────────────────


def default_box_client(
    box_name: str,
    box_cfg: Mapping[str, Any],
) -> BaydClient | SshBridgeClient | AutoFallbackClient:
    """Build a direct ``BaydClient`` (with optional multiplexed SSH fallback) from box config."""
    transport = str(box_cfg.get("transport") or "auto").lower()
    bearer = (
        str(box_cfg["bearer_token"])
        if box_cfg.get("bearer_token")
        else (os.environ.get("BAYD_TOKEN") or os.environ.get("BAYD_BEARER_TOKEN"))
    )
    tailnet_device = (
        str(box_cfg["tailnet_device"])
        if box_cfg.get("tailnet_device")
        else (os.environ.get("BAY_TAILNET_DEVICE") or os.environ.get("BAYD_TAILNET_DEVICE"))
    )
    ssh_host = str(box_cfg.get("ssh_host") or box_cfg.get("tailnet_ip") or box_name)
    ssh_user = str(box_cfg.get("ssh_user") or "root")
    ssh_port = int(box_cfg.get("ssh_port") or 22)

    ssh_client = SshBridgeClient(
        host=ssh_host,
        box_name=box_name,
        user=ssh_user,
        port=ssh_port,
    )
    if transport == "ssh":
        return ssh_client

    bayd_url = str(box_cfg.get("bayd_url") or "").strip()
    if not bayd_url:
        host = str(box_cfg.get("tailnet_ip") or box_cfg.get("host") or box_name)
        port = int(box_cfg.get("bayd_port") or DEFAULT_BAYD_PORT)
        scheme = str(box_cfg.get("bayd_scheme") or "http")
        bayd_url = f"{scheme}://{host}:{port}"

    bayd_client = BaydClient(
        bayd_url,
        box_name=box_name,
        bearer_token=bearer,
        tailnet_device=tailnet_device,
    )
    if transport == "bayd":
        return bayd_client
    return AutoFallbackClient(bayd_client, ssh_client)


def _resolve_client(
    box_name: str,
    box_cfg: Mapping[str, Any],
    *,
    box_clients: Mapping[str, Any] | None = None,
    client_factory: ClientFactory | None = None,
) -> Any:
    if box_clients and box_name in box_clients:
        return box_clients[box_name]
    if client_factory is not None:
        return client_factory(box_name, box_cfg)
    return default_box_client(box_name, box_cfg)


# ── Policy evaluation & cryptographic human approval ────────────────────────


def _compute_approval_digest(
    env: str,
    box_plans: Mapping[str, Mapping[str, Any]],
    box_manifests: Mapping[str, HostManifest] | None = None,
) -> str:
    """Compute a deterministic SHA-256 digest binding planned actions & desired state.

    Excludes ephemeral compilation metadata (``manifest_id``, ``compiled_at``,
    per-encryption nonces) while cryptographically binding every planned action,
    container ``config_hash``/``image``, env file ``sha256``, and Traefik route
    so approvals remain valid for the exact same plan and fail closed on any drift.
    """
    canonical: dict[str, Any] = {"env": env, "boxes": {}}
    for bname in sorted(box_plans):
        bp = box_plans[bname]
        entry: dict[str, Any] = {
            "summary": bp.get("summary", {}),
            "actions": bp.get("actions", []),
        }
        if box_manifests and bname in box_manifests:
            mf = box_manifests[bname]
            entry["containers"] = [
                {
                    "name": c.name,
                    "image": c.image,
                    "type": c.type,
                    "config_hash": c.config_hash,
                }
                for c in sorted(mf.containers, key=lambda x: x.name)
            ]
            entry["env_digests"] = [
                {"service": e.service, "path": e.path, "sha256": e.sha256}
                for e in sorted(mf.env_files, key=lambda x: (x.service, x.path))
            ]
            entry["routes"] = [
                {
                    "domain": r.domain,
                    "path_prefix": r.path_prefix,
                    "service_name": r.service_name,
                    "backends": [b.url for b in r.backends],
                }
                for r in sorted(mf.traefik_routes, key=lambda x: (x.domain, x.path_prefix))
            ]
        canonical["boxes"][bname] = entry
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


def evaluate_plan_policy(
    box_plans: Mapping[str, Mapping[str, Any]],
    policy: PolicySpec,
    *,
    env: str,
    box_manifests: Mapping[str, HostManifest] | None = None,
) -> dict[str, Any]:
    """Evaluate a multi-box plan against ``PolicySpec`` guardrails."""
    blast_radius = 0
    remove_count = 0
    recreate_count = 0
    canary_count = 0
    create_or_start_count = 0
    accessory_mutations: list[str] = []
    reasons: list[str] = []

    accessory_names: set[str] = set()
    if box_manifests:
        for mf in box_manifests.values():
            for spec in mf.containers:
                if spec.type == "accessory":
                    accessory_names.add(spec.name)

    for bname, bp in sorted(box_plans.items()):
        if not bp.get("ok", False):
            reasons.append(f"box {bname!r} plan failed")
            continue
        raw_actions = bp.get("actions") or ()
        for act in raw_actions:
            if isinstance(act, Mapping):
                kind = str(act.get("kind") or "")
                target = str(act.get("name") or "")
            else:
                kind = str(act)
                target = ""
            if kind == "NoOp":
                continue
            blast_radius += 1
            if kind == "Remove":
                remove_count += 1
            elif kind == "Recreate":
                recreate_count += 1
                if target in accessory_names:
                    accessory_mutations.append(f"{bname}:{target}")
            elif kind == "CanarySwap":
                canary_count += 1
            else:
                create_or_start_count += 1

    if remove_count >= 3 or (
        blast_radius > max(policy.max_auto_blast_radius * 2, 1) and remove_count > 0
    ):
        risk = "critical"
    elif (
        remove_count > 0
        or accessory_mutations
        or blast_radius > policy.max_auto_blast_radius
    ):
        risk = "high"
    elif recreate_count > 0:
        risk = "medium"
    else:
        risk = "low"

    if remove_count > 0:
        reasons.append(f"{remove_count} destructive container removal(s)")
    if accessory_mutations:
        reasons.append(f"stateful accessory recreate(s): {', '.join(accessory_mutations)}")
    if blast_radius > policy.max_auto_blast_radius:
        reasons.append(
            f"blast radius {blast_radius} exceeds max_auto_blast_radius "
            f"({policy.max_auto_blast_radius})"
        )
    if recreate_count > 0 and risk == "medium":
        reasons.append(f"{recreate_count} non-zero-downtime container recreate(s)")

    if blast_radius == 0:
        auto_approvable = True
        requires_human_approval = False
    else:
        auto_approvable = (
            risk in policy.auto_allowed_risks
            and risk not in policy.require_human_approval
            and blast_radius <= policy.max_auto_blast_radius
        )
        requires_human_approval = not auto_approvable
        if requires_human_approval and not reasons:
            reasons.append(f"risk level {risk!r} requires human approval under policy")

    approval_digest = _compute_approval_digest(env, box_plans, box_manifests)
    return {
        "risk": risk,
        "blast_radius": blast_radius,
        "max_auto_blast_radius": policy.max_auto_blast_radius,
        "auto_approvable": auto_approvable,
        "requires_human_approval": requires_human_approval,
        "reasons": reasons,
        "approval_digest": approval_digest,
        "counts": {
            "remove": remove_count,
            "recreate": recreate_count,
            "canary_swap": canary_count,
            "create_or_start": create_or_start_count,
        },
        "policy": policy.to_dict(),
    }


def _canonical_approval_bytes(record: Mapping[str, Any]) -> bytes:
    payload = {
        "approval_digest": str(record.get("approval_digest") or ""),
        "env": str(record.get("env") or ""),
        "approver": str(record.get("approver") or ""),
        "approved_at": str(record.get("approved_at") or ""),
        "signer_key_id": str(record.get("signer_key_id") or ""),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def create_approval_record(
    plan_result: Mapping[str, Any],
    *,
    private_key_b64: str | None = None,
    approver: str = "operator",
    signer_key_id: str = "",
) -> dict[str, Any]:
    """Create a (optionally Ed25519-signed) human approval record bound to ``plan_result``."""
    pol = plan_result.get("policy_evaluation")
    digest = (
        str(pol["approval_digest"])
        if isinstance(pol, Mapping) and pol.get("approval_digest")
        else str(plan_result.get("approval_digest") or "")
    )
    if not digest:
        raise BayError("plan result missing approval_digest", code=ErrorCode.VALIDATION_ERROR)

    record: dict[str, Any] = {
        "approval_digest": digest,
        "env": str(plan_result.get("env") or ""),
        "approver": approver,
        "approved_at": _now_rfc3339(),
        "signer_key_id": signer_key_id,
        "signature": None,
    }
    if private_key_b64:
        raw_priv = base64.b64decode(private_key_b64.encode("ascii"), validate=True)
        priv = Ed25519PrivateKey.from_private_bytes(raw_priv)
        sig = priv.sign(_canonical_approval_bytes(record))
        record["signature"] = base64.b64encode(sig).decode("ascii")
    return record


_NO_SIGNER_REASON = (
    "signed approval required, but the fleet has no usable signer key "
    f"in {KEYS_PUBLIC_FILE}"
)


def _digests_equal(provided: str, expected: str) -> bool:
    # Compare bytes: compare_digest() raises TypeError on a non-ASCII str.
    return hmac.compare_digest(
        provided.encode("utf-8", "surrogatepass"), expected.encode("utf-8", "surrogatepass")
    )


def _approval_signature_valid(record: Mapping[str, Any], public_key_b64: str) -> bool:
    """Verify ``record["signature"]`` against one Ed25519 public key. Never raises."""
    sig_b64 = record.get("signature")
    if not isinstance(sig_b64, str) or not sig_b64 or not public_key_b64:
        return False
    try:
        raw_pub = base64.b64decode(public_key_b64.encode("ascii"), validate=True)
        raw_sig = base64.b64decode(sig_b64.encode("ascii"), validate=True)
        Ed25519PublicKey.from_public_bytes(raw_pub).verify(
            raw_sig, _canonical_approval_bytes(record)
        )
    except (InvalidSignature, ValueError, binascii.Error):
        return False
    return True


def _verified_approval_signer(
    record: Mapping[str, Any],
    authorized_signers: Mapping[str, str],
    fallback_public_key_b64: str,
) -> str | None:
    """Name the trusted key that signed ``record``, or ``None``.

    Same resolution order as :func:`bay_spec.signing.verify_manifest_any`, so the
    CLI and ``bayd`` trust the same keys: the signer named by ``signer_key_id``,
    then every other authorized signer, then the legacy fleet key.
    """
    key_id = str(record.get("signer_key_id") or "")
    names = sorted(authorized_signers, key=lambda name: name != key_id)
    for name in names:
        if _approval_signature_valid(record, authorized_signers[name]):
            return name
    if _approval_signature_valid(record, fallback_public_key_b64):
        return "legacy fleet key"
    return None


def verify_approval(
    expected_digest: str,
    *,
    approval_token: str | None = None,
    approval_record: Mapping[str, Any] | None = None,
    signing_public_key_b64: str | None = None,
    authorized_signers: Mapping[str, str] | None = None,
    require_signed: bool = False,
) -> tuple[bool, str]:
    """Verify a human approval token or signed approval record fail-closed.

    A signature is mandatory when the fleet has any signer key (an entry in
    ``authorized_signers`` or the legacy ``signing_public_key_b64``) or when
    ``require_signed`` is set. A bare digest token or an unsigned record is then
    refused. ``require_signed`` without any signer key refuses everything.

    ``approval_token`` may still carry a signed record as JSON or base64url.
    """
    signers = {name: pub for name, pub in (authorized_signers or {}).items() if pub}
    legacy_pub = signing_public_key_b64 or ""
    # An entry without a usable key still means that the fleet expects signatures.
    must_sign = require_signed or bool(legacy_pub) or bool(authorized_signers)
    if must_sign and not signers and not legacy_pub:
        return False, _NO_SIGNER_REASON

    rec: Mapping[str, Any] | None = approval_record

    if rec is None and approval_token:
        token = approval_token.strip()
        if not token:
            return False, "empty approval token"
        # Allow JSON-encoded or base64url-encoded approval record tokens
        if token.startswith("{"):
            try:
                parsed = json.loads(token)
                if isinstance(parsed, Mapping):
                    rec = parsed
            except ValueError:
                return False, "malformed JSON approval token"
        elif token.startswith("sha256:"):
            if must_sign:
                return (
                    False,
                    "cryptographically signed approval record required when "
                    "fleet signing key is configured",
                )
            if _digests_equal(token, expected_digest):
                return True, "digest approval token verified"
            return False, "approval token digest does not match current plan"
        else:
            try:
                decoded = base64.urlsafe_b64decode(token.encode("ascii"))
                parsed = json.loads(decoded.decode("utf-8"))
                if isinstance(parsed, Mapping):
                    rec = parsed
            except (ValueError, binascii.Error, UnicodeDecodeError):
                return False, "unrecognized approval token format"

    if rec is None:
        return False, "no human approval provided"

    provided_digest = str(rec.get("approval_digest") or "")
    if not provided_digest or not _digests_equal(provided_digest, expected_digest):
        return False, "approval record digest does not match current plan"

    if must_sign:
        if not rec.get("signature"):
            return False, "approval record missing Ed25519 signature"
        signer = _verified_approval_signer(rec, signers, legacy_pub)
        if signer is None:
            return False, "approval record Ed25519 signature verification failed"
        approver_name = rec.get("approver", "unknown")
        return (
            True,
            f"cryptographic approval verified (approver={approver_name}, signer={signer})",
        )

    return True, f"approval record verified (approver={rec.get('approver', 'unknown')})"


# ── Direct-to-box operations ────────────────────────────────────────────────


def direct_plan(
    fleet_dir: Path | str,
    env: str,
    *,
    box: str | None = None,
    project: str | None = None,
    remove_orphans: bool = False,
    secrets: Mapping[str, Mapping[str, str]] | None = None,
    extra_projects: Sequence[Mapping[str, Any]] = (),
    signing_private_key_b64: str | None = None,
    box_public_keys: Mapping[str, str] | None = None,
    policy: PolicySpec | None = None,
    box_clients: Mapping[str, Any] | None = None,
    client_factory: ClientFactory | None = None,
    max_workers: int = 8,
) -> dict[str, Any]:
    """Fan out ``/v1/plan`` concurrently across all boxes in ``env`` and evaluate ``PolicySpec``."""
    root = Path(fleet_dir)
    fleet_doc = load_fleet_doc(root)
    selected_boxes = target_boxes_for_env(fleet_doc, env, box_filter=box, fleet_dir=root)
    manifests = compile_fleet_manifests(
        root,
        env,
        box=box,
        project=project,
        secrets=secrets,
        extra_projects=extra_projects,
        signing_private_key_b64=signing_private_key_b64,
        box_public_keys=box_public_keys,
        policy=policy,
    )
    eff_policy = policy or _parse_policy(fleet_doc)

    box_results: dict[str, dict[str, Any]] = {}

    def _plan_one(bname: str) -> tuple[str, dict[str, Any]]:
        client = _resolve_client(
            bname,
            selected_boxes[bname],
            box_clients=box_clients,
            client_factory=client_factory,
        )
        try:
            res = client.plan(manifests[bname], remove_orphans=remove_orphans)
            return bname, dict(res)
        except Exception as exc:  # noqa: BLE001
            return bname, {
                "ok": False,
                "box": bname,
                "error": str(exc),
                "actions": [],
                "summary": {},
            }

    workers = max(1, min(max_workers, len(manifests)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_plan_one, bname) for bname in manifests]
        for fut in as_completed(futures):
            bname, res = fut.result()
            box_results[bname] = res

    ordered_boxes = {k: box_results[k] for k in sorted(box_results)}
    all_ok = all(bool(r.get("ok", False)) for r in ordered_boxes.values())
    policy_eval = evaluate_plan_policy(
        ordered_boxes, eff_policy, env=env, box_manifests=manifests
    )

    total_summary: dict[str, int] = {}
    for res in ordered_boxes.values():
        summ = res.get("summary")
        if isinstance(summ, Mapping):
            for k, v in summ.items():
                if isinstance(v, int):
                    total_summary[str(k)] = total_summary.get(str(k), 0) + v

    base_argv = ["bay", "v3", "up", env, "--fleet", str(root)]
    if box:
        base_argv.extend(["--box", box])
    if project:
        base_argv.extend(["--project", project])
    if remove_orphans:
        base_argv.append("--remove-orphans")

    next_actions: list[dict[str, Any]] = []
    if not all_ok:
        next_actions.append(
            {
                "id": "inspect_status",
                "description": "Inspect live box health and reachability before retrying plan.",
                "argv": ["bay", "v3", "status", env, "--fleet", str(root)],
            }
        )
    elif policy_eval["blast_radius"] == 0:
        next_actions.append(
            {
                "id": "status",
                "description": "No changes needed; inspect live fleet status.",
                "argv": ["bay", "v3", "status", env, "--fleet", str(root)],
            }
        )
    elif policy_eval["requires_human_approval"]:
        pub_keys_doc = load_v3_keys(root)
        has_signer = bool(
            pub_keys_doc.get("signing_public_key_b64")
            or pub_keys_doc.get("authorized_signers")
        )
        if has_signer:
            next_actions.append(
                {
                    "id": "approve_and_apply",
                    "description": (
                        "Human approval required by PolicySpec. A fleet signing key is "
                        "configured, so supply an Ed25519-signed approval record (JSON or "
                        "base64url) bound to approval_digest."
                    ),
                    "requires_signed_approval_record": True,
                    "approval_digest": str(policy_eval["approval_digest"]),
                    "argv": [*base_argv, "--approval-token", "<signed-approval-record>"],
                }
            )
        else:
            next_actions.append(
                {
                    "id": "approve_and_apply",
                    "description": (
                        "Human approval required by PolicySpec. Review plan and supply an "
                        "approval token or signed approval record to apply."
                    ),
                    "argv": [*base_argv, "--approval-token", str(policy_eval["approval_digest"])],
                }
            )
    else:
        next_actions.append(
            {
                "id": "apply",
                "description": "Plan is auto-approvable under PolicySpec; apply directly to boxes.",
                "argv": base_argv,
            }
        )

    return {
        "ok": all_ok,
        "fleet_name": str(fleet_doc.get("name") or root.name),
        "fleet_dir": str(root),
        "env": env,
        "boxes": ordered_boxes,
        "summary": total_summary,
        "policy_evaluation": policy_eval,
        "next_actions": next_actions,
    }


def direct_up(
    fleet_dir: Path | str,
    env: str,
    *,
    box: str | None = None,
    project: str | None = None,
    remove_orphans: bool = False,
    secrets: Mapping[str, Mapping[str, str]] | None = None,
    extra_projects: Sequence[Mapping[str, Any]] = (),
    signing_private_key_b64: str | None = None,
    box_public_keys: Mapping[str, str] | None = None,
    policy: PolicySpec | None = None,
    approval_token: str | None = None,
    approval_record: Mapping[str, Any] | None = None,
    stream_cb: StreamCallback | None = None,
    box_clients: Mapping[str, Any] | None = None,
    client_factory: ClientFactory | None = None,
    max_workers: int = 8,
    require_signed: bool = False,
) -> dict[str, Any]:
    """Verify policy approval, sign & seal manifests, and push directly to ``bayd`` in parallel.

    ``require_signed`` is for callers that must not approve their own plan, such
    as an agent. It refuses every apply on a fleet without a signer key, also an
    auto-approvable one, and it refuses any supplied approval that is not signed.
    A plan that ``PolicySpec`` auto-approves still needs no approval record.
    """
    root = Path(fleet_dir)
    fleet_doc = load_fleet_doc(root)
    selected_boxes = target_boxes_for_env(fleet_doc, env, box_filter=box, fleet_dir=root)
    manifests = compile_fleet_manifests(
        root,
        env,
        box=box,
        project=project,
        secrets=secrets,
        extra_projects=extra_projects,
        signing_private_key_b64=signing_private_key_b64,
        box_public_keys=box_public_keys,
        policy=policy,
    )
    eff_policy = policy or _parse_policy(fleet_doc)

    # Step 1: Plan first to evaluate PolicySpec guardrails fail-closed
    plan_res = direct_plan(
        root,
        env,
        box=box,
        project=project,
        remove_orphans=remove_orphans,
        secrets=secrets,
        extra_projects=extra_projects,
        signing_private_key_b64=signing_private_key_b64,
        box_public_keys=box_public_keys,
        policy=eff_policy,
        box_clients=box_clients,
        client_factory=client_factory,
        max_workers=max_workers,
    )
    if not plan_res["ok"]:
        return {
            "ok": False,
            "env": env,
            "fleet_name": plan_res["fleet_name"],
            "fleet_dir": str(root),
            "error": "pre-apply plan failed on one or more boxes",
            "plan": plan_res,
            "boxes": {},
            "forensics": [],
            "next_actions": plan_res["next_actions"],
        }

    pol_eval = plan_res["policy_evaluation"]
    pub_keys = load_v3_keys(root)
    signing_pub = (
        str(pub_keys["signing_public_key_b64"])
        if pub_keys.get("signing_public_key_b64")
        else None
    )
    authorized_signers = _extract_authorized_signers(pub_keys)
    # A malformed "authorized_signers" extracts to nothing. Fail closed on it
    # instead of treating the fleet as one without signers.
    must_sign = require_signed or bool(pub_keys.get("authorized_signers"))
    no_signer = require_signed and not signing_pub and not authorized_signers
    approval_supplied = bool(approval_token) or approval_record is not None

    approval_status = "auto_approved"
    if (
        pol_eval["requires_human_approval"]
        or no_signer
        or (require_signed and approval_supplied)
    ):
        ok_approval, reason = verify_approval(
            str(pol_eval["approval_digest"]),
            approval_token=approval_token,
            approval_record=approval_record,
            signing_public_key_b64=signing_pub,
            authorized_signers=authorized_signers,
            require_signed=must_sign,
        )
        if not ok_approval:
            refusal_actions = plan_res["next_actions"]
            if no_signer:
                # The plan suggests its own digest as the token, which cannot work here.
                # Placeholders only: a caller that can run this as is could make
                # itself a signer and approve its own plan.
                refusal_actions = [
                    {
                        "id": "configure_signer",
                        "description": (
                            "A human operator must register their own signing key for "
                            "this fleet, then sign the approval record with it."
                        ),
                        "argv": [
                            "bay",
                            "v3",
                            "keys",
                            "add-signer",
                            "<operator-name>",
                            "--pub",
                            "<operator-public-key>",
                            "--fleet",
                            str(root),
                        ],
                    }
                ]
            return {
                "ok": False,
                "policy_refused": True,
                "env": env,
                "fleet_name": plan_res["fleet_name"],
                "fleet_dir": str(root),
                "error": f"policy guardrail refused apply: {reason}",
                "policy_evaluation": pol_eval,
                "boxes": {},
                "forensics": [],
                "next_actions": refusal_actions,
            }
        approval_status = reason

    # Step 2: Push signed & per-box sealed manifests concurrently to bayd
    stream_lock = threading.Lock()

    def _apply_one(bname: str) -> tuple[str, dict[str, Any]]:
        client = _resolve_client(
            bname,
            selected_boxes[bname],
            box_clients=box_clients,
            client_factory=client_factory,
        )

        def _box_stream(ev: dict[str, Any]) -> None:
            if stream_cb is not None:
                with stream_lock:
                    stream_cb({"box": bname, **ev})

        cb = _box_stream if stream_cb is not None else None
        try:
            res = client.apply(
                manifests[bname],
                remove_orphans=remove_orphans,
                stream_cb=cb,
            )
            return bname, dict(res)
        except Exception as exc:  # noqa: BLE001
            return bname, {
                "ok": False,
                "box": bname,
                "error": str(exc),
                "forensics": [],
            }

    apply_results: dict[str, dict[str, Any]] = {}
    workers = max(1, min(max_workers, len(manifests)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_apply_one, bname) for bname in manifests]
        for fut in as_completed(futures):
            bname, res = fut.result()
            apply_results[bname] = res

    ordered = {k: apply_results[k] for k in sorted(apply_results)}
    all_ok = all(bool(r.get("ok", False)) for r in ordered.values())
    changed = any(bool(r.get("changed", False)) for r in ordered.values())

    # Collect receipts and immediately surface any ForensicBundles on failure
    receipts: dict[str, dict[str, Any]] = {}
    surfaced_forensics: list[dict[str, Any]] = []
    for bname, res in ordered.items():
        receipts[bname] = {
            "ok": bool(res.get("ok", False)),
            "changed": bool(res.get("changed", False)),
            "manifest_id": res.get("manifest_id", manifests[bname].manifest_id),
            "receipt_path": res.get("receipt_path"),
            "duration_seconds": res.get("duration_seconds"),
        }
        for bundle in res.get("forensics") or ():
            if isinstance(bundle, Mapping):
                surfaced_forensics.append({"box": bname, **dict(bundle)})

    next_actions: list[dict[str, Any]] = []
    if not all_ok:
        next_actions.append(
            {
                "id": "rollback",
                "description": "Roll back failed boxes to their previous healthy manifest.",
                "argv": ["bay", "v3", "rollback", env, "--fleet", str(root)],
            }
        )
        if surfaced_forensics:
            first = surfaced_forensics[0]
            next_actions.append(
                {
                    "id": "inspect_forensics",
                    "description": "Inspect the captured crash forensic bundle.",
                    "argv": [
                        "bay",
                        "v3",
                        "forensics",
                        env,
                        "--fleet",
                        str(root),
                        "--box",
                        str(first["box"]),
                        "--id",
                        str(first.get("bundle_id", "")),
                    ],
                }
            )
    else:
        next_actions.append(
            {
                "id": "status",
                "description": "Verify live fleet health and metrics.",
                "argv": ["bay", "v3", "status", env, "--fleet", str(root)],
            }
        )

    return {
        "ok": all_ok,
        "changed": changed,
        "fleet_name": str(fleet_doc.get("name") or root.name),
        "fleet_dir": str(root),
        "env": env,
        "approval": approval_status,
        "policy_evaluation": pol_eval,
        "boxes": ordered,
        "receipts": receipts,
        "forensics": surfaced_forensics,
        "next_actions": next_actions,
    }


def direct_status(
    fleet_dir: Path | str,
    env: str,
    *,
    box: str | None = None,
    box_clients: Mapping[str, Any] | None = None,
    client_factory: ClientFactory | None = None,
    max_workers: int = 8,
) -> dict[str, Any]:
    """Fan out ``/v1/status`` and ``/metrics`` concurrently across all boxes in ``env``."""
    root = Path(fleet_dir)
    fleet_doc = load_fleet_doc(root)
    selected_boxes = target_boxes_for_env(fleet_doc, env, box_filter=box, fleet_dir=root)
    if not selected_boxes:
        raise BayError(f"no boxes configured for env {env!r}", code=ErrorCode.NOT_FOUND)

    def _status_one(bname: str) -> tuple[str, dict[str, Any]]:
        client = _resolve_client(
            bname,
            selected_boxes[bname],
            box_clients=box_clients,
            client_factory=client_factory,
        )
        try:
            st = dict(client.status(env=env))
        except Exception as exc:  # noqa: BLE001
            return bname, {
                "ok": False,
                "box": bname,
                "error": str(exc),
                "containers": {},
                "metrics": {},
            }
        metrics_map: dict[str, float] = {}
        metrics_fn = getattr(client, "metrics", None)
        if callable(metrics_fn):
            try:
                raw_metrics = metrics_fn()
                if isinstance(raw_metrics, str):
                    metrics_map = parse_prometheus_metrics(raw_metrics)
            except Exception:  # noqa: BLE001 - metrics fetch is best-effort
                metrics_map = {}
        st["metrics"] = metrics_map
        return bname, st

    results: dict[str, dict[str, Any]] = {}
    workers = max(1, min(max_workers, len(selected_boxes)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_status_one, bname) for bname in selected_boxes]
        for fut in as_completed(futures):
            bname, res = fut.result()
            results[bname] = res

    ordered = {k: results[k] for k in sorted(results)}
    total_containers = 0
    running_containers = 0
    unhealthy_containers = 0
    drifted_containers = 0
    for st in ordered.values():
        containers = st.get("containers")
        if isinstance(containers, Mapping):
            for cdata in containers.values():
                if not isinstance(cdata, Mapping):
                    continue
                total_containers += 1
                if cdata.get("status") == "running":
                    running_containers += 1
                if cdata.get("health") == "unhealthy":
                    unhealthy_containers += 1
                if cdata.get("image_drifted"):
                    drifted_containers += 1

    all_ok = all(bool(r.get("ok", False)) for r in ordered.values())
    return {
        "ok": all_ok,
        "fleet_name": str(fleet_doc.get("name") or root.name),
        "fleet_dir": str(root),
        "env": env,
        "boxes": ordered,
        "summary": {
            "boxes_total": len(ordered),
            "boxes_healthy": sum(1 for r in ordered.values() if r.get("ok")),
            "containers_total": total_containers,
            "containers_running": running_containers,
            "containers_unhealthy": unhealthy_containers,
            "containers_drifted": drifted_containers,
        },
    }


def direct_rollback(
    fleet_dir: Path | str,
    env: str,
    *,
    box: str | None = None,
    box_clients: Mapping[str, Any] | None = None,
    client_factory: ClientFactory | None = None,
    max_workers: int = 8,
) -> dict[str, Any]:
    """Fan out ``/v1/rollback`` across target boxes in ``env``."""
    root = Path(fleet_dir)
    fleet_doc = load_fleet_doc(root)
    selected_boxes = target_boxes_for_env(fleet_doc, env, box_filter=box, fleet_dir=root)
    if not selected_boxes:
        raise BayError(f"no boxes configured for env {env!r}", code=ErrorCode.NOT_FOUND)

    def _rb_one(bname: str) -> tuple[str, dict[str, Any]]:
        client = _resolve_client(
            bname,
            selected_boxes[bname],
            box_clients=box_clients,
            client_factory=client_factory,
        )
        try:
            return bname, dict(client.rollback())
        except Exception as exc:  # noqa: BLE001
            return bname, {"ok": False, "box": bname, "error": str(exc)}

    results: dict[str, dict[str, Any]] = {}
    workers = max(1, min(max_workers, len(selected_boxes)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for fut in as_completed([pool.submit(_rb_one, b) for b in selected_boxes]):
            bname, res = fut.result()
            results[bname] = res

    ordered = {k: results[k] for k in sorted(results)}
    return {
        "ok": all(bool(r.get("ok", False)) for r in ordered.values()),
        "fleet_name": str(fleet_doc.get("name") or root.name),
        "fleet_dir": str(root),
        "env": env,
        "boxes": ordered,
    }


def direct_forensics(
    fleet_dir: Path | str,
    env: str,
    *,
    box: str | None = None,
    bundle_id: str | None = None,
    box_clients: Mapping[str, Any] | None = None,
    client_factory: ClientFactory | None = None,
) -> dict[str, Any]:
    """List or fetch crash ``ForensicBundle`` records from target boxes."""
    root = Path(fleet_dir)
    fleet_doc = load_fleet_doc(root)
    selected_boxes = target_boxes_for_env(fleet_doc, env, box_filter=box, fleet_dir=root)
    if not selected_boxes:
        raise BayError(f"no boxes configured for env {env!r}", code=ErrorCode.NOT_FOUND)

    if bundle_id:
        for bname, bcfg in selected_boxes.items():
            client = _resolve_client(
                bname, bcfg, box_clients=box_clients, client_factory=client_factory
            )
            try:
                res = dict(client.get_forensic(bundle_id))
                if res.get("ok"):
                    return {"ok": True, "box": bname, "forensic": res.get("forensic")}
            except BaydClientError as exc:
                if exc.status_code == 404:
                    continue
                return {"ok": False, "box": bname, "error": str(exc)}
        return {
            "ok": False,
            "error": f"forensic bundle {bundle_id!r} not found across {sorted(selected_boxes)}",
        }

    all_bundles: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    for bname, bcfg in selected_boxes.items():
        client = _resolve_client(
            bname, bcfg, box_clients=box_clients, client_factory=client_factory
        )
        try:
            res = dict(client.list_forensics())
            for item in res.get("forensics") or ():
                if isinstance(item, Mapping):
                    all_bundles.append({"box": bname, **dict(item)})
        except Exception as exc:  # noqa: BLE001
            errors[bname] = str(exc)

    all_bundles.sort(key=lambda x: str(x.get("captured_at") or ""), reverse=True)
    return {
        "ok": len(errors) == 0,
        "env": env,
        "forensics": all_bundles,
        "errors": errors,
    }


def direct_logs(
    fleet_dir: Path | str,
    env: str,
    service: str,
    *,
    box: str | None = None,
    tail: int = 200,
    scrub: bool = True,
    box_clients: Mapping[str, Any] | None = None,
    client_factory: ClientFactory | None = None,
) -> dict[str, Any]:
    """Fetch (optionally scrubbed) container logs directly from ``bayd``."""
    root = Path(fleet_dir)
    fleet_doc = load_fleet_doc(root)
    selected_boxes = target_boxes_for_env(fleet_doc, env, box_filter=box, fleet_dir=root)
    if not selected_boxes:
        raise BayError(f"no boxes configured for env {env!r}", code=ErrorCode.NOT_FOUND)

    logs_by_box: dict[str, dict[str, Any]] = {}
    for bname, bcfg in selected_boxes.items():
        client = _resolve_client(
            bname, bcfg, box_clients=box_clients, client_factory=client_factory
        )
        try:
            logs_by_box[bname] = dict(client.logs(service, tail=tail, scrub=scrub))
        except Exception as exc:  # noqa: BLE001
            logs_by_box[bname] = {"ok": False, "box": bname, "error": str(exc)}

    any_ok = any(bool(v.get("ok")) for v in logs_by_box.values())
    return {
        "ok": any_ok,
        "env": env,
        "service": service,
        "scrubbed": scrub,
        "tail": tail,
        "boxes": logs_by_box,
    }


# ── Declarative Headscale ACL compilation & bidirectional audit ─────────────


def compile_fleet_acl(
    fleet_dir: Path | str,
    *,
    operators: Sequence[Mapping[str, Any]] | None = None,
    tailnet_routes: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compile and bidirectionally audit a declarative Headscale ACL from fleet + projects."""
    root = Path(fleet_dir)
    fleet_doc = load_fleet_doc(root)
    raw_boxes = fleet_doc.get("boxes")
    boxes: dict[str, dict[str, Any]] = (
        {str(k): dict(v) for k, v in raw_boxes.items() if isinstance(v, Mapping)}
        if isinstance(raw_boxes, Mapping)
        else {}
    )
    default_box = str(fleet_doc.get("default_box") or "")

    acl_projects: list[dict[str, Any]] = []
    expected_peers: list[tuple[str, str]] = []

    for _toml_path, proj_doc in _discover_project_tomls(root):
        deploy_map = proj_doc.get("deploy")
        proj_boxes: set[str] = set()
        if isinstance(deploy_map, Mapping):
            for dep_cfg in deploy_map.values():
                if not isinstance(dep_cfg, Mapping):
                    continue
                if isinstance(dep_cfg.get("boxes"), list | tuple):
                    proj_boxes.update(str(b) for b in dep_cfg["boxes"])
                elif dep_cfg.get("box"):
                    proj_boxes.add(str(dep_cfg["box"]))
                elif default_box:
                    proj_boxes.add(default_box)
        sorted_boxes = sorted(proj_boxes)
        if len(sorted_boxes) >= 2:
            for idx, a in enumerate(sorted_boxes):
                for b in sorted_boxes[idx + 1 :]:
                    expected_peers.append((a, b))
        port = int(proj_doc.get("port") or 443)
        acl_projects.append(
            {
                "name": str(proj_doc.get("name") or ""),
                "boxes": sorted_boxes,
                "ports": [port, 443] if port != 443 else [443],
                "allow": list(proj_doc.get("allow") or ()),
                "tailnet": list(proj_doc.get("tailnet") or ()),
            }
        )

    # Optional bay.acl.toml for operators and explicit cross-box routes
    eff_operators: list[Mapping[str, Any]] = list(operators or ())
    eff_routes: list[Mapping[str, Any]] = list(tailnet_routes or ())
    acl_file = root / "bay.acl.toml"
    if acl_file.is_file():
        acl_doc = tomllib.loads(acl_file.read_text(encoding="utf-8"))
        if isinstance(acl_doc, Mapping):
            if not eff_operators and isinstance(acl_doc.get("operators"), list):
                eff_operators = [o for o in acl_doc["operators"] if isinstance(o, Mapping)]
            if not eff_routes and isinstance(acl_doc.get("routes"), list):
                eff_routes = [r for r in acl_doc["routes"] if isinstance(r, Mapping)]

    # Fleet [tailnet] operators / ingress routes
    tailnet_cfg = fleet_doc.get("tailnet")
    if isinstance(tailnet_cfg, Mapping):
        if not eff_operators and isinstance(tailnet_cfg.get("operators"), list):
            eff_operators = [o for o in tailnet_cfg["operators"] if isinstance(o, Mapping)]
        ingress_box = str(tailnet_cfg.get("ingress_box") or "").strip()
        raw_routes = tailnet_cfg.get("routes")
        if ingress_box and isinstance(raw_routes, Mapping):
            for rcfg in raw_routes.values():
                if not isinstance(rcfg, Mapping):
                    continue
                upstream = str(rcfg.get("upstream") or "")
                # Extract peer box if upstream points to a known box name
                for candidate_box in boxes:
                    if f"://{candidate_box}" in upstream and candidate_box != ingress_box:
                        eff_routes.append(
                            {
                                "from": ingress_box,
                                "to": candidate_box,
                                "ports": 443,
                                "bidirectional": True,
                            }
                        )
                        expected_peers.append((ingress_box, candidate_box))

    policy = compile_headscale_acl(
        boxes=boxes,
        projects=acl_projects,
        operators=eff_operators,
        tailnet_routes=eff_routes,
    )
    findings = audit_acl_bidirectional(
        policy,
        expected_peers=expected_peers,
        boxes=boxes,
    )
    return {
        "ok": len(findings) == 0,
        "fleet_name": str(fleet_doc.get("name") or root.name),
        "fleet_dir": str(root),
        "policy": policy,
        "expected_peers": [list(p) for p in expected_peers],
        "findings": findings,
    }


def audit_fleet_acl(
    fleet_dir: Path | str,
    *,
    policy: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Audit an existing Headscale ACL policy (or the fleet's compiled policy) bidirectionally."""
    compiled = compile_fleet_acl(fleet_dir)
    if policy is None:
        return compiled
    root = Path(fleet_dir)
    fleet_doc = load_fleet_doc(root)
    raw_boxes = fleet_doc.get("boxes")
    boxes = (
        {str(k): dict(v) for k, v in raw_boxes.items() if isinstance(v, Mapping)}
        if isinstance(raw_boxes, Mapping)
        else {}
    )
    expected_peers = [
        (str(pair[0]), str(pair[1]))
        for pair in compiled.get("expected_peers", ())
        if isinstance(pair, list | tuple) and len(pair) == 2
    ]
    findings = audit_acl_bidirectional(policy, expected_peers=expected_peers, boxes=boxes)
    return {
        "ok": len(findings) == 0,
        "fleet_name": compiled["fleet_name"],
        "fleet_dir": str(root),
        "policy": dict(policy),
        "expected_peers": [list(p) for p in expected_peers],
        "findings": findings,
    }
