"""Ed25519 manifest signing and fail-closed verification.

Canonical JSON serialization excludes only the ``signature`` field so every
other field (including ``signer_key_id``, ``box_name``, ``containers``, and
``policy``) is cryptographically bound to the signature.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
from collections.abc import Mapping
from dataclasses import replace

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from .models import HostManifest

_ED25519_KEY_LEN = 32
_ED25519_SIG_LEN = 64


def canonical_manifest_bytes(manifest: HostManifest) -> bytes:
    """Return canonical UTF-8 JSON bytes for ``manifest``, ignoring ``signature``."""
    payload = manifest.to_dict()
    payload.pop("signature", None)
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def manifest_digest(manifest: HostManifest) -> str:
    """Return ``sha256:<hex>`` digest of ``manifest`` (ignoring ``signature``)."""
    digest = hashlib.sha256(canonical_manifest_bytes(manifest)).hexdigest()
    return f"sha256:{digest}"


def generate_signing_keypair() -> tuple[str, str]:
    """Generate an Ed25519 keypair as ``(public_key_b64, private_key_b64)``."""
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key()
    pub_bytes = public_key.public_bytes(Encoding.Raw, PublicFormat.Raw)
    priv_bytes = private_key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    return (
        base64.b64encode(pub_bytes).decode("ascii"),
        base64.b64encode(priv_bytes).decode("ascii"),
    )


def sign_manifest(
    manifest: HostManifest,
    private_key_b64: str,
    key_id: str = "",
) -> HostManifest:
    """Return a normalised copy of ``manifest``, signed with the Ed25519 private key.

    The box parses the JSON and builds the signed bytes again from its own
    model, which turns ``shm_size = "256m"`` into bytes and ``interval = "5s"``
    into nanoseconds. A signature over the values as they were written never
    verified there. So the manifest goes through that same parse first, and
    the parsed one is signed. Send the RETURNED manifest, not the argument.
    ``config_hash`` is carried as it is, so no container is recreated.

    Raises ValueError for a value that the box would refuse.
    """
    raw_priv = base64.b64decode(private_key_b64.encode("ascii"), validate=True)
    if len(raw_priv) != _ED25519_KEY_LEN:
        raise ValueError(f"Ed25519 private key must be {_ED25519_KEY_LEN} bytes")
    private_key = Ed25519PrivateKey.from_private_bytes(raw_priv)

    signer_id = key_id if key_id else manifest.signer_key_id
    parsed = HostManifest.from_dict(manifest.to_dict())
    unsigned = replace(parsed, signature=None, signer_key_id=signer_id)
    sig_bytes = private_key.sign(canonical_manifest_bytes(unsigned))
    return replace(unsigned, signature=base64.b64encode(sig_bytes).decode("ascii"))


def verify_manifest(manifest: HostManifest, public_key_b64: str) -> bool:
    """Verify ``manifest.signature`` against ``public_key_b64`` (fail-closed).

    Returns ``False`` on any missing signature, malformed key/signature, or
    tampered manifest field. Never raises on verification failure.
    """
    if not manifest.signature or not public_key_b64:
        return False
    try:
        raw_pub = base64.b64decode(public_key_b64.encode("ascii"), validate=True)
        raw_sig = base64.b64decode(manifest.signature.encode("ascii"), validate=True)
        if len(raw_pub) != _ED25519_KEY_LEN or len(raw_sig) != _ED25519_SIG_LEN:
            return False
        public_key = Ed25519PublicKey.from_public_bytes(raw_pub)
        public_key.verify(raw_sig, canonical_manifest_bytes(manifest))
        return True
    except (InvalidSignature, ValueError, binascii.Error, UnicodeEncodeError):
        return False


def verify_manifest_any(
    manifest: HostManifest,
    authorized_signers: Mapping[str, str],
    *,
    fallback_public_key_b64: str = "",
) -> tuple[bool, str]:
    """Verify ``manifest`` against ``authorized_signers`` or a legacy fallback key.

    Fail-closed: returns ``(False, "")`` whenever ``manifest.signature`` is empty or
    no configured public key verifies the canonical manifest bytes.

    Resolution order:
    1. If ``manifest.signer_key_id`` is present in ``authorized_signers``, verify
       against that signer's public key and return ``(True, manifest.signer_key_id)``.
    2. Otherwise iterate ``authorized_signers.items()`` and return
       ``(True, signer_name)`` on the first valid verification.
    3. If ``fallback_public_key_b64`` is non-empty and verifies, return
       ``(True, "default")``. The name in the manifest is only what its author
       claims: with the fallback key nothing ties it to a known signer.
    """
    if not manifest.signature:
        return False, ""

    key_id = manifest.signer_key_id or ""
    if key_id and key_id in authorized_signers:
        if verify_manifest(manifest, authorized_signers[key_id]):
            return True, key_id

    for signer_name, public_key_b64 in authorized_signers.items():
        if signer_name == key_id:
            continue
        if verify_manifest(manifest, public_key_b64):
            return True, signer_name

    if fallback_public_key_b64 and verify_manifest(manifest, fallback_public_key_b64):
        return True, "default"

    return False, ""
