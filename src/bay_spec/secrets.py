"""Per-box asymmetric sealed-box secret encryption and dual-window rotation.

Uses X25519 ephemeral-static Diffie-Hellman + HKDF-SHA256 + AES-256-GCM from
``cryptography`` (zero external binary dependency). Each ciphertext binds the
target ``box_name`` into both HKDF ``info`` and AES-GCM AAD so an envelope
encrypted for box A cannot be replayed onto box B.
"""
from __future__ import annotations

import base64
import binascii
import hmac
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Self

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

ENVELOPE_ALG = "x25519-aes256gcm"
_X25519_KEY_LEN = 32
_AES_KEY_LEN = 32
_GCM_NONCE_LEN = 12


class SecretDecryptionError(ValueError):
    """Raised when a per-box secret envelope fails authentication or decryption."""


def _b64_encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _b64_decode(value: str, label: str) -> bytes:
    try:
        return base64.b64decode(value.encode("ascii"), validate=True)
    except (ValueError, binascii.Error, UnicodeEncodeError) as exc:
        raise SecretDecryptionError(f"invalid base64 for {label}") from exc


def _derive_aead_key(
    shared_secret: bytes,
    ephemeral_pub: bytes,
    recipient_pub: bytes,
    box_name: str,
) -> bytes:
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=_AES_KEY_LEN,
        salt=ephemeral_pub + recipient_pub,
        info=f"bay-v3-box-secrets:{box_name}".encode(),
    )
    return hkdf.derive(shared_secret)


def _envelope_aad(box_name: str, ephemeral_pub: bytes) -> bytes:
    return f"bay-v3:{ENVELOPE_ALG}:{box_name}:".encode() + ephemeral_pub


def generate_box_keypair() -> tuple[str, str]:
    """Generate an X25519 keypair as ``(public_key_b64, private_key_b64)``."""
    private_key = X25519PrivateKey.generate()
    public_key = private_key.public_key()
    pub_bytes = public_key.public_bytes(Encoding.Raw, PublicFormat.Raw)
    priv_bytes = private_key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    return _b64_encode(pub_bytes), _b64_encode(priv_bytes)


def encrypt_secrets_for_box(
    secrets: Mapping[str, str],
    box_public_key_b64: str,
    box_name: str,
) -> dict[str, str]:
    """Encrypt ``secrets`` for a specific box using X25519 + HKDF-SHA256 + AES-256-GCM."""
    if not box_name.strip():
        raise ValueError("box_name must be non-empty")
    recipient_pub_bytes = _b64_decode(box_public_key_b64, "box_public_key_b64")
    if len(recipient_pub_bytes) != _X25519_KEY_LEN:
        raise ValueError(f"X25519 public key must be {_X25519_KEY_LEN} bytes")
    recipient_pub = X25519PublicKey.from_public_bytes(recipient_pub_bytes)

    eph_priv = X25519PrivateKey.generate()
    eph_pub_bytes = eph_priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    shared_secret = eph_priv.exchange(recipient_pub)

    aes_key = _derive_aead_key(shared_secret, eph_pub_bytes, recipient_pub_bytes, box_name)
    nonce = os.urandom(_GCM_NONCE_LEN)
    aad = _envelope_aad(box_name, eph_pub_bytes)

    plaintext = json.dumps(
        {str(k): str(v) for k, v in secrets.items()},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    ciphertext = AESGCM(aes_key).encrypt(nonce, plaintext, aad)
    return {
        "alg": ENVELOPE_ALG,
        "box": box_name,
        "ephemeral_pub": _b64_encode(eph_pub_bytes),
        "nonce": _b64_encode(nonce),
        "ciphertext": _b64_encode(ciphertext),
    }


def decrypt_secrets_for_box(
    payload: Mapping[str, str],
    box_private_key_b64: str,
    expected_box: str,
) -> dict[str, str]:
    """Decrypt a sealed secret envelope and verify AAD binding to ``expected_box``."""
    if not expected_box.strip():
        raise SecretDecryptionError("expected_box must be non-empty")
    if payload.get("alg") != ENVELOPE_ALG:
        raise SecretDecryptionError(f"unsupported envelope algorithm: {payload.get('alg')!r}")
    declared_box = payload.get("box")
    if declared_box != expected_box:
        raise SecretDecryptionError(
            f"envelope box mismatch: payload targets {declared_box!r}, expected {expected_box!r}"
        )

    priv_bytes = _b64_decode(box_private_key_b64, "box_private_key_b64")
    if len(priv_bytes) != _X25519_KEY_LEN:
        raise SecretDecryptionError(f"X25519 private key must be {_X25519_KEY_LEN} bytes")
    eph_pub_b64 = payload.get("ephemeral_pub")
    nonce_b64 = payload.get("nonce")
    ct_b64 = payload.get("ciphertext")
    if not eph_pub_b64 or not nonce_b64 or not ct_b64:
        raise SecretDecryptionError("envelope missing required fields")

    eph_pub_bytes = _b64_decode(eph_pub_b64, "ephemeral_pub")
    nonce = _b64_decode(nonce_b64, "nonce")
    ciphertext = _b64_decode(ct_b64, "ciphertext")
    if len(eph_pub_bytes) != _X25519_KEY_LEN or len(nonce) != _GCM_NONCE_LEN:
        raise SecretDecryptionError("invalid ephemeral key or nonce length")

    recipient_priv = X25519PrivateKey.from_private_bytes(priv_bytes)
    recipient_pub_bytes = recipient_priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    eph_pub = X25519PublicKey.from_public_bytes(eph_pub_bytes)
    shared_secret = recipient_priv.exchange(eph_pub)

    aes_key = _derive_aead_key(shared_secret, eph_pub_bytes, recipient_pub_bytes, expected_box)
    aad = _envelope_aad(expected_box, eph_pub_bytes)
    try:
        plaintext = AESGCM(aes_key).decrypt(nonce, ciphertext, aad)
    except InvalidTag as exc:
        raise SecretDecryptionError("envelope authentication failed") from exc

    try:
        decoded = json.loads(plaintext.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SecretDecryptionError("decrypted payload is not valid JSON") from exc
    if not isinstance(decoded, Mapping):
        raise SecretDecryptionError("decrypted payload must be a JSON object")
    return {str(k): str(v) for k, v in decoded.items()}


def _parse_rfc3339(value: str) -> datetime:
    normalized = value.replace("Z", "+00:00")
    dt = datetime.fromisoformat(normalized)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


@dataclass(frozen=True)
class DualWindowRotation:
    """Zero-downtime secret rotation holding an ``active`` and optional ``previous`` secret."""

    active: str
    previous: str | None = None
    expires_at: str | None = None

    def is_previous_valid(self, now: datetime | None = None) -> bool:
        """Return True if ``previous`` is present and within its grace window."""
        if not self.previous:
            return False
        if not self.expires_at:
            return True
        current = now or datetime.now(UTC)
        if current.tzinfo is None:
            current = current.replace(tzinfo=UTC)
        return current < _parse_rfc3339(self.expires_at)

    def accepted_values(self, now: datetime | None = None) -> tuple[str, ...]:
        """Return currently valid secrets (``active`` plus non-expired ``previous``)."""
        if self.previous and self.is_previous_valid(now=now):
            return (self.active, self.previous)
        return (self.active,)

    def matches(self, candidate: str, now: datetime | None = None) -> bool:
        """Constant-time check whether ``candidate`` matches any accepted secret."""
        matched = False
        for valid in self.accepted_values(now=now):
            if hmac.compare_digest(candidate, valid):
                matched = True
        return matched

    def rotate(
        self,
        new_secret: str,
        *,
        window_seconds: int = 3600,
        now: datetime | None = None,
    ) -> DualWindowRotation:
        """Promote ``new_secret`` to ``active`` and retain current ``active`` for the window."""
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        current = now or datetime.now(UTC)
        if current.tzinfo is None:
            current = current.replace(tzinfo=UTC)
        expiry = (current + timedelta(seconds=window_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return DualWindowRotation(
            active=new_secret,
            previous=self.active,
            expires_at=expiry,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "previous": self.previous,
            "expires_at": self.expires_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        return cls(
            active=str(data["active"]),
            previous=str(data["previous"]) if data.get("previous") is not None else None,
            expires_at=str(data["expires_at"]) if data.get("expires_at") is not None else None,
        )
