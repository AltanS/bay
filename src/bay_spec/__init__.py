"""Bay v3 declarative specification IR, signing, per-box secrets, and compilers."""
from __future__ import annotations

from .acl import audit_acl_bidirectional, compile_headscale_acl
from .compiler import compile_box_manifest, compile_spec_hash
from .models import (
    SCHEMA_VERSION,
    AccessMode,
    BackendTarget,
    BackupTargetSpec,
    BuildTargetSpec,
    ConfigFileSpec,
    EgressPolicy,
    EgressRuleSpec,
    EnvFileSpec,
    HostManifest,
    JobSpec,
    LogArchiveSpec,
    PolicySpec,
    TraefikRouteSpec,
    compute_env_sha256,
    container_spec_from_dict,
    container_spec_to_dict,
    render_env_file,
)
from .secrets import (
    ENVELOPE_ALG,
    DualWindowRotation,
    SecretDecryptionError,
    decrypt_secrets_for_box,
    encrypt_secrets_for_box,
    generate_box_keypair,
)
from .signing import (
    canonical_manifest_bytes,
    generate_signing_keypair,
    manifest_digest,
    sign_manifest,
    verify_manifest,
)
from .traefik import compile_traefik_dynamic_config

__all__ = [
    "AccessMode",
    "BackendTarget",
    "BackupTargetSpec",
    "BuildTargetSpec",
    "ConfigFileSpec",
    "DualWindowRotation",
    "ENVELOPE_ALG",
    "EgressPolicy",
    "EgressRuleSpec",
    "EnvFileSpec",
    "HostManifest",
    "JobSpec",
    "LogArchiveSpec",
    "PolicySpec",
    "SCHEMA_VERSION",
    "SecretDecryptionError",
    "TraefikRouteSpec",
    "audit_acl_bidirectional",
    "canonical_manifest_bytes",
    "compile_box_manifest",
    "compile_headscale_acl",
    "compile_spec_hash",
    "compile_traefik_dynamic_config",
    "compute_env_sha256",
    "container_spec_from_dict",
    "container_spec_to_dict",
    "decrypt_secrets_for_box",
    "encrypt_secrets_for_box",
    "generate_box_keypair",
    "generate_signing_keypair",
    "manifest_digest",
    "render_env_file",
    "sign_manifest",
    "verify_manifest",
]
