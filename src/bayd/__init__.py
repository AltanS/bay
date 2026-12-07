"""Bay v3 host reconciliation daemon (bayd)."""
from __future__ import annotations

from .builder import BuildRunner, HostBuilder, WebhookAuthError, verify_github_signature
from .config import BaydConfig, config_from_dict, load_config
from .forensics import (
    ForensicBundle,
    capture_forensics,
    list_forensics,
    load_forensic,
    scrub_logs,
    should_auto_rollback,
)
from .reconciler import (
    BAYD_VERSION,
    HostHooks,
    HostReconciler,
    ManifestVerificationError,
    SignatureVerificationError,
)
from .server import BaydHTTPServer, create_server
from .state import BaydState, StateStore, atomic_write_bytes, atomic_write_json
from .telemetry import TelemetryRegistry

__all__ = [
    "BAYD_VERSION",
    "BaydConfig",
    "BaydHTTPServer",
    "BaydState",
    "BuildRunner",
    "ForensicBundle",
    "HostBuilder",
    "HostHooks",
    "HostReconciler",
    "ManifestVerificationError",
    "SignatureVerificationError",
    "StateStore",
    "TelemetryRegistry",
    "WebhookAuthError",
    "atomic_write_bytes",
    "atomic_write_json",
    "capture_forensics",
    "config_from_dict",
    "create_server",
    "list_forensics",
    "load_config",
    "load_forensic",
    "scrub_logs",
    "should_auto_rollback",
    "verify_github_signature",
]
