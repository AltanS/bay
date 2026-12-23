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
import socket
import subprocess
import threading
import tomllib
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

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
from bay_spec.traefik import compile_traefik_dynamic_config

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


def _signer_exists(name: str, where: str) -> BayError:
    return BayError(
        f"signer {name!r} already exists in {where}; nothing changed. To replace it, add a "
        f"signer with another name and then run `bay v3 keys revoke-signer {name}` "
        "(`bay v3 keys rotate` makes a new key for a box, not for a signer)",
        code=ErrorCode.CONFLICT,
    )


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
    It never replaces an existing signer or private key file.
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
    key_file = root / KEYS_PRIVATE_DIR / SIGNERS_SUBDIR / f"{name}.ed25519.key"
    existing_pub = load_v3_keys(root)
    authorized_signers = _extract_authorized_signers(existing_pub)
    existed = name in authorized_signers
    if generate and existed:
        raise _signer_exists(name, KEYS_PUBLIC_FILE)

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
        key_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(key_file.parent, 0o700)
        try:
            fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as exc:
            raise _signer_exists(name, str(key_file)) from exc
        private_key_path = str(key_file)
        key_doc = (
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
            + "\n"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(key_doc)
        except BaseException:
            key_file.unlink(missing_ok=True)
            raise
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

    authorized_signers[name] = pub_b64

    pub_doc: dict[str, Any] = dict(existing_pub)
    pub_doc.setdefault("schema_version", 3)
    pub_doc["updated_at"] = now
    pub_doc.setdefault("signing_key_id", "")
    pub_doc.setdefault("signing_public_key_b64", "")
    pub_doc.setdefault("boxes", {})
    pub_doc["authorized_signers"] = dict(sorted(authorized_signers.items()))

    pub_path = root / KEYS_PUBLIC_FILE
    try:
        _atomic_write_text(
            pub_path,
            json.dumps(pub_doc, indent=2, sort_keys=True) + "\n",
            mode=0o644,
        )
    except BaseException:
        # A private key that nobody trusts is of no use, and it blocks the next try.
        if generate:
            key_file.unlink(missing_ok=True)
        raise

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


def _local_public_keys(root: Path, box: str | None) -> dict[str, str]:
    """``{public key: key id}`` of the private keys on this machine, for ``box`` or for signing.

    ``bay v3 keys init`` and ``bay migrate prepare`` use different file names, and
    the second one writes JSON. Both are read here. The key id can be empty.
    """
    private_dir = root / KEYS_PRIVATE_DIR
    paths = (
        (private_dir / f"box-{box}.key", private_dir / "boxes" / f"{box}.x25519.key")
        if box is not None
        else (private_dir / SIGNING_ED25519_KEY_FILE, private_dir / SIGNING_KEY_FILE)
    )
    found: dict[str, str] = {}
    for path in paths:
        loaded = _read_ed25519_private_key_file(path)
        if loaded is None:
            continue
        try:
            raw = base64.b64decode(loaded[0].encode("ascii"), validate=True)
            private_key = (
                X25519PrivateKey.from_private_bytes(raw)
                if box is not None
                else Ed25519PrivateKey.from_private_bytes(raw)
            )
        except (ValueError, binascii.Error):
            continue
        public = private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        found.setdefault(base64.b64encode(public).decode("ascii"), loaded[1])
    return found


def resolve_published_key(
    fleet_dir: Path | str,
    published_public_key_b64: str,
    *,
    box: str | None = None,
) -> tuple[str, str, str]:
    """The key that a key command must keep, as ``(public_key_b64, key_id, warning)``.

    ``box`` selects the X25519 key of a box. Without it, the fleet signing key is
    meant. The boxes trust the published key, so it always wins. A second
    workstation has no private key only because private keys are not in git, and a
    new key made there would lock everybody out. ``warning`` says that then.

    With no published key, the answer is the key of this machine. All three parts
    are empty when there is none either: only then may the caller make a new key.
    """
    local = _local_public_keys(Path(fleet_dir), box)
    if not published_public_key_b64:
        for public_key, key_id in local.items():
            return public_key, key_id, ""
        return "", "", ""
    if published_public_key_b64 in local:
        return published_public_key_b64, local[published_public_key_b64], ""
    what = f"the key of box {box!r}" if box is not None else "the fleet signing key"
    state = "another private key is" if local else "its private key is not"
    advice = f"Copy {KEYS_PRIVATE_DIR}/ from the machine that has it"
    if box is None:
        advice += ", or add this machine with `bay v3 keys add-signer <name> --generate`"
    return (
        published_public_key_b64,
        "",
        f"{KEYS_PUBLIC_FILE} has {what}, but {state} on this machine. "
        f"The published key stays. {advice}.",
    )


def _write_private_key(path: Path, private_key_b64: str, *, replace: bool) -> None:
    if path.exists() and not replace:
        raise BayError(
            f"{path} exists, but Bay cannot read a private key from it; it was not replaced",
            code=ErrorCode.CONFLICT,
            hint="Move the file away and run the command again.",
        )
    _atomic_write_text(path, private_key_b64 + "\n", mode=0o600)


def init_v3_keys(
    fleet_dir: Path | str,
    boxes: Sequence[str] | None = None,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Generate Ed25519 fleet signing keys & per-box X25519 keypairs.

    Private keys are stored in gitignored ``<fleet_dir>/.bay-keys/`` with mode
    ``0600`` (directory mode ``0700``). Public keys are written to
    ``<fleet_dir>/bay.v3.keys.json``. A published public key is replaced only with
    ``force``; ``warnings`` names each one whose private key is not here.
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

    warnings: list[str] = []
    changed = False

    published_sign = str(existing_pub.get("signing_public_key_b64") or "")
    sign_pub = key_id = warning = ""
    if not force:
        sign_pub, key_id, warning = resolve_published_key(root, published_sign)
    if warning:
        warnings.append(warning)
    created_signing = not sign_pub
    if created_signing:
        sign_pub, sign_priv = generate_signing_keypair()
        _write_private_key(private_dir / SIGNING_KEY_FILE, sign_priv, replace=force)
    if sign_pub == published_sign:
        key_id = str(existing_pub.get("signing_key_id") or key_id)
    else:
        changed = True
    key_id = key_id or f"fleet-{hashlib.sha256(sign_pub.encode('ascii')).hexdigest()[:12]}"

    existing_box_pubs = existing_pub.get("boxes")
    box_pub_map: dict[str, dict[str, Any]] = (
        {str(k): dict(v) for k, v in existing_box_pubs.items() if isinstance(v, Mapping)}
        if isinstance(existing_box_pubs, Mapping)
        else {}
    )
    created_boxes: list[str] = []
    for box_name in box_list:
        published = str(box_pub_map.get(box_name, {}).get("public_key_b64") or "")
        bpub = warning = ""
        if not force:
            bpub, _box_key_id, warning = resolve_published_key(root, published, box=box_name)
        if warning:
            warnings.append(warning)
        if not bpub:
            bpub, bpriv = generate_box_keypair()
            _write_private_key(private_dir / f"box-{box_name}.key", bpriv, replace=force)
            created_boxes.append(box_name)
        if bpub != published:
            box_pub_map[box_name] = {
                "public_key_b64": bpub,
                "key_id": f"box-{box_name}-{hashlib.sha256(bpub.encode('ascii')).hexdigest()[:10]}",
                "created_at": now,
            }
            changed = True

    pub_path = root / KEYS_PUBLIC_FILE
    changed = changed or not pub_path.is_file()
    if changed:
        public_doc: dict[str, Any] = {
            **existing_pub,
            "schema_version": 3,
            "updated_at": now,
            "signing_key_id": key_id,
            "signing_public_key_b64": sign_pub,
            "authorized_signers": dict(sorted(_extract_authorized_signers(existing_pub).items())),
            "boxes": dict(sorted(box_pub_map.items())),
        }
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
        "changed": changed,
        "warnings": warnings,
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
    """Rotate a box's X25519 keypair, or seal a new value of a named secret for the box.

    Bay stores no secret here: the caller gets the sealed envelope back. A named
    secret with no ``new_value`` is refused, and no file changes.
    """
    if not box_name.strip():
        raise BayError("box_name must be non-empty", code=ErrorCode.VALIDATION_ERROR)
    if secret_name and not new_value:
        return {
            "ok": False,
            "mode": "dual_window_secret",
            "box": box_name,
            "secret_name": secret_name,
            "error": f"{secret_name}: no value given, nothing changed",
            "hint": "Set the new value with `bay vault edit <env>`, then deploy.",
        }
    root = Path(fleet_dir)
    private_dir = root / KEYS_PRIVATE_DIR
    private_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(private_dir, 0o700)
    _ensure_gitignore_entry(root, f"{KEYS_PRIVATE_DIR}/")

    pub_doc = load_v3_keys(root)
    now = _now_rfc3339()

    # Mode 1: Named application/daemon secret dual-window rotation
    if secret_name and new_value:
        if current_value:
            rotation = DualWindowRotation(active=current_value).rotate(
                new_value, window_seconds=window_seconds
            )
        else:
            rotation = DualWindowRotation(active=new_value)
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


@dataclass
class CompileNotes:
    """What a compile could not put into the manifests.

    ``direct_plan`` shows these texts as warnings. ``direct_up`` does not apply a
    manifest that has any. No text holds a secret value.
    """

    #: Secrets with no value, or a secrets file that cannot be read.
    secrets: list[str] = field(default_factory=list)
    #: Parts that run on a selected box and that no v3 manifest contains.
    left_out: list[str] = field(default_factory=list)
    #: Settings that v3 does not read.
    unsupported: list[str] = field(default_factory=list)


def _load_local_secrets(
    fleet_dir: Path, env: str, problems: list[str] | None = None
) -> dict[str, dict[str, str]]:
    """Optionally load local unversioned secrets from ``.bay-secrets.<env>.json``.

    A file that cannot be read gives no secrets and one text in ``problems``.
    """
    problems = [] if problems is None else problems
    candidate = fleet_dir / f".bay-secrets.{env}.json"
    if not candidate.is_file():
        return {}
    try:
        raw = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        problems.append(f"{candidate.name} cannot be read as JSON")
        return {}
    if not isinstance(raw, Mapping):
        problems.append(f"{candidate.name} is not a JSON object")
        return {}
    out: dict[str, dict[str, str]] = {}
    for svc, vals in raw.items():
        if isinstance(vals, Mapping):
            out[str(svc)] = {str(k): str(v) for k, v in vals.items()}
    return out


def _vault_file(env: str) -> str:
    return f"group_vars/{env}/secrets.yml"


def _read_vault_secrets_map(
    fleet_dir: Path, env: str, problems: list[str] | None = None
) -> dict[str, str]:
    """Read ``secrets:`` mapping from ``group_vars/<env>/secrets.yml`` (decrypting if vaulted).

    A file that cannot be read gives no secrets and one text in ``problems``. The
    text never quotes the file or a parser: both can show a secret value.
    """
    problems = [] if problems is None else problems
    rel = _vault_file(env)
    secrets_file = fleet_dir / rel
    if not secrets_file.is_file():
        return {}
    try:
        yaml_text = secrets_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        problems.append(f"{rel} cannot be read")
        return {}

    if yaml_text.lstrip().startswith("$ANSIBLE_VAULT"):
        vault_pass = fleet_dir / ".vault_pass"
        if not vault_pass.is_file():
            problems.append(f"{rel} is encrypted, and the fleet has no .vault_pass file here")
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
        except (OSError, subprocess.SubprocessError) as exc:
            problems.append(f"{rel} was not decrypted: ansible-vault gave {type(exc).__name__}")
            return {}
        if proc.returncode != 0:
            problems.append(
                f"{rel} was not decrypted: ansible-vault ended with exit code {proc.returncode}. "
                "Check .vault_pass"
            )
            return {}
        yaml_text = proc.stdout

    try:
        from ruamel.yaml import YAML

        parsed = YAML(typ="safe").load(yaml_text)
    except Exception:  # noqa: BLE001 - any parser error means the same here
        problems.append(f"{rel} is not valid YAML")
        return {}
    if parsed is None:
        return {}
    raw_secrets = parsed.get("secrets") if isinstance(parsed, Mapping) else parsed
    if raw_secrets is None:
        return {}
    if not isinstance(raw_secrets, Mapping):
        problems.append(f"{rel} has no `secrets:` table")
        return {}
    return {str(k): str(v) for k, v in raw_secrets.items() if v is not None}


def _secret_prefix(project_name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", project_name).upper()


def _secret_names(level: Mapping[str, Any], prefix: str) -> dict[str, tuple[str, ...]]:
    """``{variable: vault keys to try, in order}`` of one ``secrets``/``fleet_secrets`` level."""
    names: dict[str, tuple[str, ...]] = {}
    raw_sec = level.get("secrets")
    if isinstance(raw_sec, Sequence) and not isinstance(raw_sec, str | bytes):
        names.update({str(key): (f"{prefix}_{key}", str(key)) for key in raw_sec})
    raw_fleet = level.get("fleet_secrets")
    if isinstance(raw_fleet, Mapping):
        names.update({str(var): (str(key),) for var, key in raw_fleet.items()})
    elif isinstance(raw_fleet, Sequence) and not isinstance(raw_fleet, str | bytes):
        names.update({str(key): (str(key),) for key in raw_fleet})
    return names


def _secrets_without_value(
    doc: Mapping[str, Any], env: str, resolved: Mapping[str, Mapping[str, str]]
) -> list[str]:
    """One text for each secret that ``doc`` declares for ``env`` and that has no value."""
    name = str(doc["name"])
    prefix = _secret_prefix(name)
    deploy_env = _table(_table(doc.get("deploy")).get(env))
    # As in v2, the list of the environment replaces the one at the top.
    main = {**doc, "secrets": deploy_env.get("secrets", doc.get("secrets"))}
    declared = {name: _secret_names(main, prefix)}
    for svc_key, svc in _table(doc.get("services")).items():
        if isinstance(svc, Mapping):
            declared[f"{name}-{svc_key}"] = _secret_names(svc, prefix)
    return [
        f"{service}: the secret {var} has no value (key {keys[0]} in {_vault_file(env)})"
        for service, names in declared.items()
        for var, keys in names.items()
        if var not in resolved.get(service, {})
    ]


def _extract_vault_secrets_for_projects(
    fleet_dir: Path,
    env: str,
    project_docs: Sequence[Mapping[str, Any]],
    problems: list[str] | None = None,
) -> dict[str, dict[str, str]]:
    """Map declared ``secrets`` / ``fleet_secrets`` from ``bay.toml`` to Ansible Vault values."""
    vault_map = _read_vault_secrets_map(fleet_dir, env, problems)
    if not vault_map:
        return {}

    def _collect(
        svc_name: str,
        prefix: str,
        level: Mapping[str, Any],
        target: dict[str, dict[str, str]],
    ) -> None:
        resolved: dict[str, str] = {}
        for var, keys in _secret_names(level, prefix).items():
            found = next((vault_map[key] for key in keys if key in vault_map), None)
            if found is not None:
                resolved[var] = found
        if resolved:
            target.setdefault(svc_name, {}).update(resolved)

    out: dict[str, dict[str, str]] = {}
    for doc in project_docs:
        pname = str(doc.get("name") or "")
        if not pname:
            continue
        prefix = _secret_prefix(pname)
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


def _table(raw: Any) -> Mapping[str, Any]:
    return raw if isinstance(raw, Mapping) else {}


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


#: Access modes that a v3 route has. ``internal`` means no route at all.
_ROUTED_ACCESS_MODES = ("public", "tailnet", "vpn")


def _merge_access(base: Any, override: Any) -> dict[str, Any]:
    """The access table of an environment: key by key over the base, as in v2.

    A table inside it, such as ``limits``, merges by one more level.
    """
    merged = dict(_table(base))
    for key, value in _table(override).items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = {**merged[key], **value}
        else:
            merged[key] = value
    return merged


def _access_mode(where: str, access: Mapping[str, Any], *, inherited: str | None = None) -> str:
    """The access mode of one routed service. Raise for each one that v3 cannot enforce.

    There is no default: a wrong or missing mode must never become ``public``.
    """
    mode = access.get("mode", inherited)
    if mode == "internal":
        return "internal"
    if mode not in _ROUTED_ACCESS_MODES:
        found = "access.mode is missing" if mode is None else f"access.mode {mode!r} is unknown"
        raise BayError(
            f"{where}: {found}; use public, tailnet or internal",
            code=ErrorCode.VALIDATION_ERROR,
            field="access.mode",
        )
    if access.get("password"):
        raise BayError(
            f"{where}: v3 cannot enforce access.password, so the app would be open without it",
            code=ErrorCode.VALIDATION_ERROR,
            field="access.password",
            hint="Deploy this app with `bay up`.",
        )
    return str(mode)


_REPO_HOST_RE = re.compile(
    r"^(?:[a-z][a-z0-9+.-]*://)?(?:[^@/\s]+@)?[^/:\s]+(?::\d+/|[:/])", re.IGNORECASE
)


def _repo_full_name(raw: str) -> str:
    """``owner/name`` of a git URL, the form in which a GitHub push names the repository.

    ``owner/name`` itself, and anything that is no URL, comes back as it is.
    """
    text = raw.strip()
    path = _REPO_HOST_RE.sub("", text, count=1) if ":" in text else text
    return path.strip("/").removesuffix(".git")


@dataclass(frozen=True)
class _KeyLevel:
    """What v3 does with each key of one table of ``bay.toml`` or ``[resources.*]``."""

    #: v3 compiles the key into the manifest.
    compiled: frozenset[str]
    #: The key changes nothing on a box, or another v3 command reads it.
    no_effect: frozenset[str] = frozenset()
    #: v3 drops the key. This set is only a record: a key in no set is reported too.
    unsupported: frozenset[str] = frozenset()


def _keys(text: str) -> frozenset[str]:
    return frozenset(text.split())


#: Each key of the schemas is in one set of its level, and a test checks that. A
#: new schema key thus needs a decision here.
_V3_KEYS: dict[str, _KeyLevel] = {
    "app": _KeyLevel(
        _keys(
            "name image port command release health replicas memory shm_size cpus zero_downtime "
            "secrets fleet_secrets env access build mounts jobs services deploy boxes"
        ),
        _keys("fleet publish allow tailnet"),
        _keys("dns update logs logs_max_size log_rotation expose needs backup"),
    ),
    "deploy": _KeyLevel(
        _keys(
            "box boxes domain branch track image port command release health replicas memory "
            "shm_size cpus zero_downtime secrets env access services build"
        ),
        unsupported=_keys("aliases tailnet_hosts redirect dns update logs"),
    ),
    "deploy.service": _KeyLevel(_keys("domain")),
    "deploy.build": _KeyLevel(frozenset(), unsupported=_keys("args")),
    "service": _KeyLevel(
        _keys(
            "inherit image command port health memory cpus replicas zero_downtime path domain "
            "access env secrets fleet_secrets"
        ),
        unsupported=_keys(
            "build shm_size dns egress egress_clients egress_fleet egress_ports update logs "
            "log_rotation expose mounts needs backup"
        ),
    ),
    "access": _KeyLevel(
        _keys("mode"), unsupported=_keys("open locked limits password identity")
    ),
    "build": _KeyLevel(
        _keys("repo dockerfile context strategy"),
        unsupported=_keys("memory watch ignore args secrets"),
    ),
    "mount": _KeyLevel(_keys("path volume"), unsupported=_keys("from owner backup mode")),
    "job": _KeyLevel(_keys("name schedule command timeout"), unsupported=_keys("memory")),
    "resource": _KeyLevel(
        _keys(
            "kind box image port command memory shm_size cpus network_mode volumes env health "
            "backup pitr"
        ),
        unsupported=_keys("expose update secrets files files_mode"),
    ),
    "resource.backup": _KeyLevel(
        _keys(
            "method schedule databases pitr_wal_enabled wal_archive_bucket restore_test_schedule"
        ),
        unsupported=_keys("retain source_path format max_age_hours"),
    ),
}


def _dropped_keys(level: str, table: Any, prefix: str = "") -> list[str]:
    """The set keys of ``table`` that v3 does not read, each with ``prefix``."""
    known = _V3_KEYS[level]
    return [
        f"{prefix}{key}"
        for key in _table(table)
        if key not in known.compiled and key not in known.no_effect
    ]


def _need_names(raw: Any) -> list[str]:
    return [str(name) for name in raw] if isinstance(raw, list | tuple | Mapping) else []


def _unsupported_app_settings(doc: Mapping[str, Any], env: str) -> list[str]:
    """Each setting of ``doc`` that has an effect in v2 and none in v3.

    ``needs`` is not here, :func:`_left_out_parts` explains it.
    """
    deploy = _table(_table(doc.get("deploy")).get(env))
    at = f"deploy.{env}"
    found = _dropped_keys("app", doc) + _dropped_keys("deploy", deploy, f"{at}.")
    found += _dropped_keys("build", doc.get("build"), "build.")
    found += _dropped_keys("deploy.build", deploy.get("build"), f"{at}.build.")
    for key, override in _table(deploy.get("services")).items():
        found += _dropped_keys("deploy.service", override, f"{at}.services.{key}.")
    for level, key in (("mount", "mounts"), ("job", "jobs")):
        for item in doc.get(key) or ():
            found += _dropped_keys(level, item, f"{key}.")

    access = _merge_access(doc.get("access"), deploy.get("access"))
    if access.get("mode") != "internal":
        found += _dropped_keys("access", access, "access.")
    if isinstance(deploy.get("cpus") or doc.get("cpus"), str):
        found.append("cpus (write it as a number, without quotes)")
    top_secrets = doc.get("secrets") or ()
    if "secrets" in deploy and set(top_secrets) - set(deploy["secrets"] or ()):
        found.append(f"{at}.secrets (v3 adds it to the top-level list and does not replace it)")

    for key, svc in _table(doc.get("services")).items():
        if not isinstance(svc, Mapping):
            continue
        prefix = f"services.{key}."
        found += _dropped_keys("service", svc, prefix)
        found += _dropped_keys("access", svc.get("access"), f"{prefix}access.")
        if isinstance(svc.get("cpus"), str):
            found.append(f"{prefix}cpus (write it as a number, without quotes)")
        # v2 inherits unless the file says no, and it includes the secrets.
        if svc.get("inherit", True) is False:
            continue
        if deploy.get("secrets", top_secrets) or doc.get("fleet_secrets"):
            found.append(f"{prefix}inherit (v3 does not pass the secrets of the app)")
        elif "inherit" not in svc and (doc.get("env") or deploy.get("env")):
            found.append(f"{prefix}inherit (not set, and v3 then does not pass the env)")
    return sorted({key for key in found if key.rpartition(".")[2] != "needs"})


def _target_boxes(
    doc: Mapping[str, Any], env: str, *, default_box: str, env_boxes: Sequence[str]
) -> list[str]:
    """The boxes on which v3 puts the ``env`` deploy of ``doc``."""
    deploy_env = _table(_table(doc.get("deploy")).get(env))
    raw_boxes = deploy_env.get("boxes") or doc.get("boxes")
    if isinstance(raw_boxes, list | tuple) and raw_boxes:
        return [str(b) for b in raw_boxes]
    if deploy_env.get("box"):
        return [str(deploy_env["box"])]
    if default_box and default_box in env_boxes:
        return [default_box]
    if env_boxes:
        return [env_boxes[0]]
    return [default_box] if default_box else []


def _resource_boxes(raw_res: Mapping[str, Any], default_box: str) -> list[str]:
    placed = raw_res.get("box", default_box)
    if isinstance(placed, list | tuple):
        return [str(b) for b in placed]
    return [placed] if isinstance(placed, str) else []


def _read_lock(path: Path) -> Mapping[str, Any] | None:
    """A ``bay.lock``, or None when the file is not a lock that this function can read."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, Mapping) and isinstance(raw.get("envs", {}), Mapping) else None


def _left_out_parts(
    root: Path,
    fleet_doc: Mapping[str, Any],
    env: str,
    *,
    selected_boxes: Sequence[str],
    targets: Mapping[str, Sequence[str]],
    docs: Sequence[Mapping[str, Any]],
    project: str | None,
) -> list[str]:
    """What runs on the selected boxes and is in no v3 manifest, one text for each part.

    ``targets`` has the v3 boxes of each project with a ``bay.toml`` in the fleet.
    ``docs`` are the ones that go to a selected box. The locks tell what `bay up`
    deployed, so they also show the apps whose ``bay.toml`` is in their own repository.
    """
    default_box = str(fleet_doc.get("default_box") or "")
    found: list[str] = []
    projects_root = root / "projects"
    locks = {path.parent.name: path for path in sorted(projects_root.glob("*/bay.lock"))}
    for path in sorted(projects_root.glob("*.lock")):  # the layout of a format 1 fleet
        locks.setdefault(path.stem, path)

    for name, path in locks.items():
        if project and name != project:
            continue
        lock = _read_lock(path)
        if lock is None:
            found.append(f"{name}: {path.relative_to(root)} cannot be read")
            continue
        for lock_env, record in _table(lock.get("envs")).items():
            box = str(_table(record).get("box") or default_box)
            if box not in selected_boxes:
                continue
            if name not in targets:
                found.append(
                    f"{name}: it has a lock for box {box}, but this fleet has no "
                    f"projects/{name}/bay.toml"
                )
                break
            if lock_env != env:
                found.append(
                    f"{name}: its {lock_env} deploy is on box {box} too, and v3 compiles only {env}"
                )
            elif box not in targets[name]:
                v3_boxes = ", ".join(targets[name]) or "no box"
                found.append(f"{name}: its lock has box {box}, but v3 puts it on {v3_boxes}")
    if project and project not in targets and project not in locks:
        found.append(f"{project}: this fleet has no projects/{project}/bay.toml")

    for doc in docs:
        needs = _need_names(doc.get("needs"))
        for svc in _table(doc.get("services")).values():
            needs += _need_names(_table(svc).get("needs"))
        if needs:
            found.append(
                f"{doc['name']}: v3 does not connect `needs` ({', '.join(sorted(set(needs)))})"
            )
    if not project:
        for name, raw_res in sorted(_table(fleet_doc.get("resources")).items()):
            res = _table(raw_res)
            on_box = set(_resource_boxes(res, default_box)) & set(selected_boxes)
            if res.get("secrets") and on_box:
                found.append(f"resource {name}: v3 does not send its secrets")
    return found


def _unsupported_resource_settings(
    fleet_doc: Mapping[str, Any], selected_boxes: Sequence[str]
) -> list[str]:
    default_box = str(fleet_doc.get("default_box") or "")
    found: list[str] = []
    for name, raw_res in sorted(_table(fleet_doc.get("resources")).items()):
        res = _table(raw_res)
        if not set(_resource_boxes(res, default_box)) & set(selected_boxes):
            continue
        keys = [key for key in _dropped_keys("resource", res) if key != "secrets"]
        keys += _dropped_keys("resource.backup", res.get("backup"), "backup.")
        if isinstance(res.get("cpus"), str):
            keys.append("cpus (write it as a number, without quotes)")
        if keys:
            found.append(f"resource {name}: v3 does not apply {', '.join(sorted(keys))}")
    return found


def _project_dict_from_bay_toml(
    doc: Mapping[str, Any],
    *,
    env: str,
    default_box: str,
    env_boxes: Sequence[str],
    default_domain: str,
    lock_repo: str = "",
) -> list[dict[str, Any]]:
    """Convert one parsed ``bay.toml`` into project dicts for ``compile_box_manifest``.

    ``lock_repo`` is the git URL in the lock. A build without its own ``repo`` uses it.
    """
    deploy_map = doc.get("deploy")
    if not isinstance(deploy_map, Mapping) or env not in deploy_map:
        return []
    deploy_env = deploy_map[env]
    if not isinstance(deploy_env, Mapping):
        return []

    name = str(doc["name"])
    target_boxes = _target_boxes(doc, env, default_box=default_box, env_boxes=env_boxes)

    image = str(deploy_env.get("image") or doc.get("image") or f"{name}:latest")
    port = int(deploy_env.get("port") or doc.get("port") or 8080)
    replicas = int(deploy_env.get("replicas") or doc.get("replicas") or 1)
    domain = str(deploy_env.get("domain") or "").strip()
    access_mode = _access_mode(name, _merge_access(doc.get("access"), deploy_env.get("access")))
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
            "repo": _repo_full_name(str(raw_build.get("repo") or lock_repo or name)),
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
            svc_access = "internal"
            if svc_domain:
                # As in v2, a service takes over only the mode of the app.
                svc_access = _access_mode(
                    svc_full_name, _table(raw_svc.get("access")), inherited=access_mode
                )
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
                    "domain": svc_domain if svc_access != "internal" else "",
                    "path_prefix": svc_path,
                    "access": svc_access,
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
        target_boxes = [b for b in _resource_boxes(raw_res, default_box) if b in env_boxes]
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
    strict_secrets: bool = False,
    notes: CompileNotes | None = None,
) -> dict[str, HostManifest]:
    """Compile ``bay.fleet.toml`` + ``projects/*/bay.toml`` into signed ``HostManifest`` per box.

    ``notes`` receives what the manifests do not contain. With ``strict_secrets``,
    a secret with no value or a secrets file that cannot be read raises instead.
    """
    notes = CompileNotes() if notes is None else notes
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
    targets: dict[str, list[str]] = {}
    for toml_path, proj_doc in _discover_project_tomls(root):
        pname = str(proj_doc.get("name") or "")
        if project and pname != project:
            continue
        targets[pname] = []
        if not isinstance(_table(proj_doc.get("deploy")).get(env), Mapping):
            continue
        targets[pname] = _target_boxes(
            proj_doc, env, default_box=default_box, env_boxes=env_box_names
        )
        if targets[pname] and not set(targets[pname]) & set(selected_boxes):
            continue
        discovered_docs.append(proj_doc)
        lock = _read_lock(toml_path.with_name("bay.lock"))
        compiled_projects.extend(
            _project_dict_from_bay_toml(
                proj_doc,
                env=env,
                default_box=default_box,
                env_boxes=env_box_names,
                default_domain=default_domain,
                lock_repo=str(_table(lock).get("repo") or ""),
            )
        )

    for extra in extra_projects:
        if project and str(extra.get("name") or "") != project:
            continue
        compiled_projects.append(dict(extra))
        targets.setdefault(str(extra.get("name") or ""), list(extra.get("boxes") or ()))

    notes.left_out += _left_out_parts(
        root,
        fleet_doc,
        env,
        selected_boxes=list(selected_boxes),
        targets=targets,
        docs=discovered_docs,
        project=project,
    )
    if not project:
        notes.unsupported += _unsupported_resource_settings(fleet_doc, list(selected_boxes))
    for doc in discovered_docs:
        if dropped := _unsupported_app_settings(doc, env):
            notes.unsupported.append(f"{doc['name']}: v3 does not apply {', '.join(dropped)}")

    # Resolve keys and secrets
    pub_keys_doc = load_v3_keys(root)
    eff_signing_key = signing_private_key_b64
    eff_key_id = signer_key_id
    if eff_signing_key is None:
        loaded_key = load_local_signing_key(root, signer_name=signer_key_id)
        if signer_key_id and (loaded_key is None or loaded_key[1] != signer_key_id):
            # The search falls back to the fleet key. A manifest signed with that one
            # must not carry the name of another signer.
            raise BayError(
                f"the private key of signer {signer_key_id!r} is not on this machine",
                code=ErrorCode.NOT_FOUND,
                hint="`bay v3 keys list` shows which signer keys are here.",
            )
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

    secret_problems: list[str] = []
    merged_secrets = _extract_vault_secrets_for_projects(
        root, env, discovered_docs, secret_problems
    )
    for svc, kv in _load_local_secrets(root, env, secret_problems).items():
        merged_secrets.setdefault(svc, {}).update(kv)
    if secrets:
        for svc, values in secrets.items():
            merged_secrets.setdefault(str(svc), {}).update(
                {str(k): str(v) for k, v in values.items()}
            )
    if not secret_problems:  # else each secret is missing for the same reason
        for doc in discovered_docs:
            secret_problems += _secrets_without_value(doc, env, merged_secrets)
    if strict_secrets and secret_problems:
        raise BayError(
            "secrets are missing, so nothing was sent: " + "; ".join(secret_problems),
            code=ErrorCode.CONFIG_ERROR,
            hint=f"`bay vault edit {env}` opens the secrets file.",
        )
    notes.secrets += secret_problems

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


def _planned_actions(plan: Mapping[str, Any]) -> list[tuple[str, str]]:
    """``(kind, container name)`` of each action in a plan answer."""
    return [
        (str(act.get("kind") or ""), str(act.get("name") or ""))
        if isinstance(act, Mapping)
        else (str(act), "")
        for act in plan.get("actions") or ()
    ]


#: Parts of a manifest that differ between two compiles of the same files.
_VOLATILE_MANIFEST_KEYS = (
    "manifest_id",
    "compiled_at",
    "fleet_commit",
    "signature",
    "signer_key_id",
)


def _canonical_manifest(manifest: HostManifest) -> dict[str, Any]:
    """Everything in ``manifest`` that a person approves.

    Sealed env payloads are random, and plain ones are secret. The ``sha256`` of
    each env file stands for both.
    """
    doc = manifest.to_dict()
    for key in _VOLATILE_MANIFEST_KEYS:
        doc.pop(key, None)
    doc["env_files"] = [
        {k: v for k, v in entry.items() if k not in ("plaintext", "encrypted_box_payload")}
        for entry in doc["env_files"]
    ]
    return doc


def _compute_approval_digest(
    env: str,
    box_plans: Mapping[str, Mapping[str, Any]],
    box_manifests: Mapping[str, HostManifest] | None = None,
) -> str:
    """Compute a deterministic SHA-256 digest binding planned actions & desired state.

    It covers the full manifest of each box, not only its containers: a changed
    route, access mode, job, release command or file needs a new approval. Two
    compiles of the same files give the same digest.
    """
    canonical: dict[str, Any] = {"env": env, "boxes": {}}
    for bname in sorted(box_plans):
        bp = box_plans[bname]
        entry: dict[str, Any] = {
            "actions": _planned_actions(bp),
            "route_changes": bp.get("route_changes") or [],
        }
        if box_manifests and bname in box_manifests:
            entry["manifest"] = _canonical_manifest(box_manifests[bname])
        canonical["boxes"][bname] = entry
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


def evaluate_plan_policy(
    box_plans: Mapping[str, Mapping[str, Any]],
    policy: PolicySpec,
    *,
    env: str,
    box_manifests: Mapping[str, HostManifest] | None = None,
) -> dict[str, Any]:
    """Evaluate a multi-box plan against ``PolicySpec`` guardrails.

    Each entry in ``route_changes`` of a box plan counts as a change of high risk:
    it can open a private app without one container action.
    """
    blast_radius = 0
    route_changes: list[str] = []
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
        for change in bp.get("route_changes") or ():
            blast_radius += 1
            route_changes.append(f"{bname}: {change['change']} {change['route']}")
        for kind, target in _planned_actions(bp):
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
        or route_changes
        or blast_radius > policy.max_auto_blast_radius
    ):
        risk = "high"
    elif recreate_count > 0:
        risk = "medium"
    else:
        risk = "low"

    if remove_count > 0:
        reasons.append(f"{remove_count} destructive container removal(s)")
    if route_changes:
        reasons.append(f"route change(s): {'; '.join(route_changes)}")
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
            "route_change": len(route_changes),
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


#: An approval is for a plan that a person has just read.
MAX_APPROVAL_AGE = timedelta(hours=24)
#: How far the clock of the approver may be ahead.
_APPROVAL_CLOCK_SKEW = timedelta(minutes=5)


def _approval_time_problem(record: Mapping[str, Any], now: datetime) -> str:
    """Why the time of ``record`` is not acceptable, or an empty text."""
    try:
        approved_at = datetime.fromisoformat(str(record.get("approved_at") or ""))
    except ValueError:
        return "approval record has no valid approved_at time, so it counts as expired"
    if approved_at.tzinfo is None:
        approved_at = approved_at.replace(tzinfo=UTC)
    if now - approved_at > MAX_APPROVAL_AGE:
        hours = int(MAX_APPROVAL_AGE.total_seconds() // 3600)
        return f"approval record is older than {hours} hours; plan and approve again"
    if approved_at - now > _APPROVAL_CLOCK_SKEW:
        return "approval record has a time in the future; check the clocks and approve again"
    return ""


def verify_approval(
    expected_digest: str,
    *,
    approval_token: str | None = None,
    approval_record: Mapping[str, Any] | None = None,
    signing_public_key_b64: str | None = None,
    authorized_signers: Mapping[str, str] | None = None,
    require_signed: bool = False,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Verify a human approval token or signed approval record fail-closed.

    A signature is mandatory when the fleet has any signer key (an entry in
    ``authorized_signers`` or the legacy ``signing_public_key_b64``) or when
    ``require_signed`` is set. A bare digest token or an unsigned record is then
    refused. ``require_signed`` without any signer key refuses everything.
    A record is valid for :data:`MAX_APPROVAL_AGE` from its ``approved_at``.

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

    signer: str | None = None
    if must_sign:
        if not rec.get("signature"):
            return False, "approval record missing Ed25519 signature"
        signer = _verified_approval_signer(rec, signers, legacy_pub)
        if signer is None:
            return False, "approval record Ed25519 signature verification failed"
    if time_problem := _approval_time_problem(rec, now or datetime.now(UTC)):
        return False, time_problem
    if signer is not None:
        approver_name = rec.get("approver", "unknown")
        return (
            True,
            f"cryptographic approval verified (approver={approver_name}, signer={signer})",
        )

    return True, f"approval record verified (approver={rec.get('approver', 'unknown')})"


# ── Direct-to-box operations ────────────────────────────────────────────────


#: Containers that the Ansible roles of v2 manage. They carry the label of Bay, but
#: no v3 manifest contains them, and a v3 apply does not touch them.
_V2_INFRA_CONTAINERS = frozenset(
    {
        "traefik",
        "watchtower",
        "headscale",
        "bay-webhook",
        "zot",
        "error-pages",
        "tailnet-identity",
    }
)


@dataclass(frozen=True)
class _CompiledFleet:
    """One compile: the manifests that are planned, approved and applied."""

    root: Path
    env: str
    fleet_name: str
    boxes: Mapping[str, Mapping[str, Any]]
    manifests: Mapping[str, HostManifest]
    policy: PolicySpec
    box: str | None
    project: str | None
    remove_orphans: bool
    notes: CompileNotes


def _compile_fleet(
    fleet_dir: Path | str,
    env: str,
    *,
    box: str | None,
    project: str | None,
    remove_orphans: bool,
    policy: PolicySpec | None,
    strict_secrets: bool,
    **compile_args: Any,
) -> _CompiledFleet:
    root = Path(fleet_dir)
    fleet_doc = load_fleet_doc(root)
    notes = CompileNotes()
    eff_policy = policy or _parse_policy(fleet_doc)
    return _CompiledFleet(
        root=root,
        env=env,
        fleet_name=str(fleet_doc.get("name") or root.name),
        boxes=target_boxes_for_env(fleet_doc, env, box_filter=box, fleet_dir=root),
        manifests=compile_fleet_manifests(
            root,
            env,
            box=box,
            project=project,
            policy=eff_policy,
            strict_secrets=strict_secrets,
            notes=notes,
            **compile_args,
        ),
        policy=eff_policy,
        box=box,
        project=project,
        remove_orphans=remove_orphans,
        notes=notes,
    )


def _split_left_out(plan: dict[str, Any], *, remove_orphans: bool) -> dict[str, Any]:
    """Turn the answer to a plan with ``remove_orphans=True`` into the plan of this run.

    The ``Remove`` actions name the managed containers that the manifest leaves
    out. They go into ``not_in_manifest``. An apply without ``--remove-orphans``
    does not remove them, so then they are no actions of the plan. The value is
    None when the box gave no actions.
    """
    actions = plan.get("actions")
    if not isinstance(actions, list):
        return {**plan, "not_in_manifest": None}
    removed = {name or "(no name)" for kind, name in _planned_actions(plan) if kind == "Remove"}
    result = {**plan, "not_in_manifest": sorted(removed)}
    if remove_orphans or not removed:
        return result

    kept = [
        act
        for act, (kind, _name) in zip(actions, _planned_actions(plan), strict=True)
        if kind != "Remove"
    ]
    result["actions"] = kept
    if isinstance(plan.get("containers"), list):
        result["containers"] = [
            entry for entry in plan["containers"] if _table(entry).get("action") != "remove"
        ]
    if isinstance(plan.get("summary"), Mapping):
        result["summary"] = {k: v for k, v in plan["summary"].items() if k != "Remove"}
    if "is_noop" in plan:
        result["is_noop"] = all(kind == "NoOp" for kind, _name in _planned_actions(result))
    return result


def containers_left_out(client: Any, manifest: HostManifest) -> list[str]:
    """The managed containers on the box that ``manifest`` does not contain.

    bayd stores each manifest as the full box, so an apply drops the routes, the
    jobs and the rollback state of these. This only plans and changes nothing. The
    infrastructure containers of v2 are not in the list.
    """
    plan = _split_left_out(dict(client.plan(manifest, remove_orphans=True)), remove_orphans=False)
    if not plan.get("ok") or plan["not_in_manifest"] is None:
        raise BayError(
            f"box {manifest.box_name!r} did not say what an apply would change: "
            f"{plan.get('error') or 'its plan has no actions'}",
            code=ErrorCode.REMOTE_ERROR,
        )
    return [name for name in plan["not_in_manifest"] if name not in _V2_INFRA_CONTAINERS]


def _live_route_config(client: Any, plan: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The route table of the last apply on the box, or None when it cannot be read."""
    if plan.get("transport"):  # SSH made this plan, so bayd does not answer
        return None
    bayd = getattr(client, "bayd", client)  # AutoFallbackClient has the HTTP client inside
    try:
        config = bayd._request_json("GET", "/v1/traefik/config")
    except Exception:  # noqa: BLE001 - no answer means that the routes are unknown
        return None
    if not isinstance(config, Mapping) or not isinstance(config.get("http", {}), Mapping):
        return None
    return config


def _route_views(config: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """``{router name: the router with its services and middlewares}`` of a Traefik config."""
    http = _table(config.get("http"))
    services = _table(http.get("services"))
    middlewares = _table(http.get("middlewares"))
    views: dict[str, dict[str, Any]] = {}
    for name, router in _table(http.get("routers")).items():
        main = _table(services.get(str(_table(router).get("service"))))
        parts = _table(main.get("weighted")).get("services") or ()
        views[str(name)] = {
            "router": router,
            "service": main,
            "parts": [services.get(str(_table(part).get("name"))) for part in parts],
            "middlewares": {
                mw: middlewares.get(mw) for mw in _table(router).get("middlewares") or ()
            },
        }
    return views


def _route_changes(
    manifest: HostManifest, live: Mapping[str, Any] | None, *, created: set[str]
) -> list[dict[str, str]]:
    """The routes that an apply of ``manifest`` changes on a box with the route table ``live``.

    A new route of a container that the same plan creates is not listed, because
    the create is counted already. An unknown ``live`` counts each route.
    """

    def _rule(view: Mapping[str, Any]) -> str:
        return str(_table(view["router"]).get("rule") or "a route without a rule")

    wanted = _route_views(compile_traefik_dynamic_config(manifest.traefik_routes))
    if live is None:
        return [{"change": "not checked", "route": _rule(v)} for _name, v in sorted(wanted.items())]
    current = _route_views(live)
    own_names = {spec.name for spec in manifest.containers}
    changes: list[dict[str, str]] = []
    for name in sorted(wanted.keys() | current.keys()):
        if name not in wanted:
            changes.append({"change": "removed", "route": _rule(current[name])})
        elif name not in current:
            local = own_names & _backend_hosts(wanted[name])
            if not local or not local <= created:
                changes.append({"change": "added", "route": _rule(wanted[name])})
        elif wanted[name] != current[name]:
            parts = [key for key in wanted[name] if wanted[name][key] != current[name][key]]
            changes.append(
                {"change": f"changed ({', '.join(parts)})", "route": _rule(wanted[name])}
            )
    return changes


def _backend_hosts(view: Mapping[str, Any]) -> set[str]:
    servers = [
        server
        for service in (view["service"], *view["parts"])
        for server in _table(_table(service).get("loadBalancer")).get("servers") or ()
    ]
    return {urlsplit(str(_table(server).get("url") or "")).hostname or "" for server in servers}


def _plaintext_env_refusals(compiled: _CompiledFleet) -> list[str]:
    """Boxes without a key whose env files would go out in clear text (P1-40)."""
    found: list[str] = []
    for bname, manifest in compiled.manifests.items():
        if str(compiled.boxes[bname].get("transport") or "auto").lower() == "ssh":
            continue  # its bundle has no sealed form, and SSH encrypts the connection
        services = sorted({ef.service for ef in manifest.env_files if ef.plaintext})
        if services:
            found.append(
                f"{bname}: the box has no public key, so the env of {', '.join(services)} would "
                f"go out and stay on the box in clear text. Run `bay v3 keys init --box {bname}` "
                "and give the private key to the box"
            )
    return found


_SCOPED_REMOVE_REFUSAL = (
    "--project with --remove-orphans would remove every other container on the box"
)


def _refuse_unsafe_apply(
    compiled: _CompiledFleet, box_plans: Mapping[str, Mapping[str, Any]]
) -> list[str]:
    """Every reason why these manifests must not be applied. Empty means go.

    ``direct_up`` stops on it before the first apply, and there is no flag to skip
    it. ``direct_plan`` shows the same texts. It reads only what each deployed bayd
    already answers.
    """
    found = _plaintext_env_refusals(compiled)
    if compiled.project and compiled.remove_orphans:
        found.append(_SCOPED_REMOVE_REFUSAL)
    found += compiled.notes.left_out + compiled.notes.unsupported
    for bname, plan in box_plans.items():
        if not plan.get("ok"):
            continue
        manifest = compiled.manifests[bname]
        if compiled.project and not compiled.remove_orphans:
            found += _scope_refusal(bname, compiled.project, plan)
        found += _container_refusals(bname, manifest, plan)
    return found


def _scope_refusal(bname: str, project: str, plan: Mapping[str, Any]) -> list[str]:
    names = plan["not_in_manifest"]
    if names is None:
        return [f"{bname}: the box did not say which containers --project {project} leaves out"]
    others = [name for name in names if name not in _V2_INFRA_CONTAINERS]
    if not others:
        return []
    return [
        f"{bname}: bayd takes a manifest as the full box. With only {project} in it, the box "
        f"loses the routes, jobs and rollback state of {', '.join(others)}"
    ]


def _container_refusals(
    bname: str, manifest: HostManifest, plan: Mapping[str, Any]
) -> list[str]:
    """Containers that this plan would start with other volumes or without their route."""
    specs = {spec.name: spec for spec in manifest.containers}
    details = {
        str(entry.get("name")): entry.get("reasons")
        for entry in plan.get("containers") or ()
        if isinstance(entry, Mapping)
    }
    routed = {
        host
        for route in manifest.traefik_routes
        for host in (
            route.service_name,
            *(urlsplit(b.url).hostname for b in route.backends if b.box == bname),
        )
    }
    found: list[str] = []
    for kind, name in _planned_actions(plan):
        spec = specs.get(name)
        if kind == "NoOp" or spec is None:
            continue
        reasons = details.get(name)
        # Only the reason code counts. The free text after it can say anything.
        if any(str(reason).startswith("volumes:") for reason in reasons or ()):
            mounts = ", ".join(spec.volumes) or "no volumes"
            found.append(
                f"{bname}: {name} would start with other volumes than it has now, so without its "
                f"data. The manifest has {mounts}; `docker inspect {name}` on the box shows the "
                "current ones"
            )
        elif reasons is None and spec.volumes and kind != "Create":
            found.append(
                f"{bname}: the box did not say why {name} changes, so its volumes "
                f"({', '.join(spec.volumes)}) are not checked"
            )
        if name in routed and "traefik.enable" not in spec.labels:
            found.append(
                f"{bname}: {name} has a route, but v3 gives its container no Traefik labels, "
                "so Traefik would stop serving it"
            )
    return found


def _plan_compiled(
    compiled: _CompiledFleet,
    *,
    box_clients: Mapping[str, Any] | None,
    client_factory: ClientFactory | None,
    max_workers: int,
) -> dict[str, Any]:
    """Ask each box for the plan of its compiled manifest and evaluate the answers."""
    root, env, manifests = compiled.root, compiled.env, compiled.manifests
    box_results: dict[str, dict[str, Any]] = {}

    def _plan_one(bname: str) -> tuple[str, dict[str, Any]]:
        client = _resolve_client(
            bname,
            compiled.boxes[bname],
            box_clients=box_clients,
            client_factory=client_factory,
        )
        try:
            # A plan changes nothing. With this flag it also names the containers
            # that the manifest leaves out, and each deployed bayd supports it.
            raw = dict(client.plan(manifests[bname], remove_orphans=True))
            res = _split_left_out(raw, remove_orphans=compiled.remove_orphans)
            if res.get("ok"):
                created = {name for kind, name in _planned_actions(res) if kind == "Create"}
                live = _live_route_config(client, res)
                res["route_changes"] = _route_changes(manifests[bname], live, created=created)
            return bname, res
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
        ordered_boxes, compiled.policy, env=env, box_manifests=manifests
    )

    total_summary: dict[str, int] = {}
    for res in ordered_boxes.values():
        summ = res.get("summary")
        if isinstance(summ, Mapping):
            for k, v in summ.items():
                if isinstance(v, int):
                    total_summary[str(k)] = total_summary.get(str(k), 0) + v

    refusals = [
        *compiled.notes.secrets,
        *_refuse_unsafe_apply(compiled, ordered_boxes),
    ]
    warnings = [*refusals, *_left_out_warnings(compiled, ordered_boxes)]

    base_argv = ["bay", "v3", "up", env, "--fleet", str(root)]
    if compiled.box:
        base_argv.extend(["--box", compiled.box])
    if compiled.project:
        base_argv.extend(["--project", compiled.project])
    if compiled.remove_orphans:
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
        "fleet_name": compiled.fleet_name,
        "fleet_dir": str(root),
        "env": env,
        "boxes": ordered_boxes,
        "summary": total_summary,
        "policy_evaluation": policy_eval,
        "warnings": warnings,
        "apply_refusals": refusals,
        "next_actions": next_actions,
    }


def _left_out_warnings(
    compiled: _CompiledFleet, box_plans: Mapping[str, Mapping[str, Any]]
) -> list[str]:
    """For a full apply: the containers on each box that the manifest does not contain."""
    if compiled.project:
        return []  # _scope_refusal names them
    found: list[str] = []
    for bname, plan in box_plans.items():
        names = plan.get("not_in_manifest") or []
        if compiled.remove_orphans:
            if names:
                found.append(f"{bname}: --remove-orphans removes {', '.join(names)}")
            continue
        others = [name for name in names if name not in _V2_INFRA_CONTAINERS]
        if others:
            found.append(
                f"{bname}: the manifest does not contain {', '.join(others)}. An apply leaves "
                "them running, but bayd drops their routes, jobs and rollback state"
            )
    return found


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
    strict_secrets: bool = False,
) -> dict[str, Any]:
    """Fan out ``/v1/plan`` concurrently across all boxes in ``env`` and evaluate ``PolicySpec``.

    ``apply_refusals`` has each reason for which ``direct_up`` would stop, and
    ``warnings`` has these and the rest. A secret with no value is one of them,
    unless ``strict_secrets`` makes it an error here too.
    """
    compiled = _compile_fleet(
        fleet_dir,
        env,
        box=box,
        project=project,
        remove_orphans=remove_orphans,
        policy=policy,
        strict_secrets=strict_secrets,
        secrets=secrets,
        extra_projects=extra_projects,
        signing_private_key_b64=signing_private_key_b64,
        box_public_keys=box_public_keys,
    )
    return _plan_compiled(
        compiled,
        box_clients=box_clients,
        client_factory=client_factory,
        max_workers=max_workers,
    )


def _apply_refused(
    root: Path, env: str, refusals: Sequence[str], *, project: str | None
) -> dict[str, Any]:
    """The answer of ``direct_up`` when it stops for a reason that no approval changes."""
    pinned_plan = ["bay", "--fleet", str(root), "plan", env]
    if project:
        pinned_plan += ["--project", project]
    return {
        "ok": False,
        "refused": True,
        "env": env,
        "fleet_name": str(load_fleet_doc(root).get("name") or root.name),
        "fleet_dir": str(root),
        "error": f"apply refused, nothing was changed: {'; '.join(refusals)}",
        "refusals": list(refusals),
        "boxes": {},
        "forensics": [],
        "next_actions": [
            {
                "id": "pinned_plan",
                "description": "Plan the normal pinned deploy, which handles all of this.",
                "argv": pinned_plan,
            }
        ],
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

    The manifests are compiled once: the boxes get the same objects that they
    planned and that the approval covers. A plan with ``apply_refusals`` is never
    applied, and a secret with no value raises.
    """
    if project and remove_orphans:
        return _apply_refused(Path(fleet_dir), env, [_SCOPED_REMOVE_REFUSAL], project=project)
    compiled = _compile_fleet(
        fleet_dir,
        env,
        box=box,
        project=project,
        remove_orphans=remove_orphans,
        policy=policy,
        strict_secrets=True,
        secrets=secrets,
        extra_projects=extra_projects,
        signing_private_key_b64=signing_private_key_b64,
        box_public_keys=box_public_keys,
    )
    root, manifests = compiled.root, compiled.manifests
    # A plan request already holds the env files, so this check comes before it.
    if plaintext := _plaintext_env_refusals(compiled):
        return _apply_refused(root, env, plaintext, project=project)

    # Step 1: Plan first to evaluate PolicySpec guardrails fail-closed
    plan_res = _plan_compiled(
        compiled,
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
    if plan_res["apply_refusals"]:
        return {
            **_apply_refused(root, env, plan_res["apply_refusals"], project=project),
            "policy_evaluation": pol_eval,
        }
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
            compiled.boxes[bname],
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
        "fleet_name": compiled.fleet_name,
        "fleet_dir": str(root),
        "env": env,
        "approval": approval_status,
        "policy_evaluation": pol_eval,
        "warnings": plan_res["warnings"],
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
        failed: dict[str, str] = {}
        for bname, bcfg in selected_boxes.items():
            client = _resolve_client(
                bname, bcfg, box_clients=box_clients, client_factory=client_factory
            )
            try:
                res = dict(client.get_forensic(bundle_id))
                if res.get("ok"):
                    return {"ok": True, "box": bname, "forensic": res.get("forensic")}
            except BaydClientError as exc:
                if exc.status_code != 404:
                    failed[bname] = str(exc)
        error = f"forensic bundle {bundle_id!r} not found across {sorted(selected_boxes)}"
        if failed:
            error += "; no answer from " + "; ".join(f"{b}: {msg}" for b, msg in failed.items())
        return {"ok": False, "error": error, "errors": failed}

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
                try:
                    host = urlsplit(upstream).hostname or ""
                except ValueError:
                    host = ""
                for candidate_box in boxes:
                    # Equal, not "contains": eu1 must not match the host eu10.
                    is_host = candidate_box.lower() in (host, host.partition(".")[0])
                    if is_host and candidate_box != ingress_box:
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
