"""Configuration loading and safe defaults for the Bay v3 host daemon (bayd)."""
from __future__ import annotations

import json
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bay_reconcile.models import ReconcilerConfig
from bay_reconcile.observe import MANAGED_LABEL

DEFAULT_STATE_DIR = Path("/var/lib/bay/bayd")
DEFAULT_RECEIPTS_DIR = Path("/var/lib/bay/receipts")
DEFAULT_FORENSICS_DIR = Path("/var/lib/bay/forensics")
DEFAULT_ENV_DIR = Path("/etc/bay/env")
DEFAULT_CONFIG_DIR = Path("/etc/bay/config")


@dataclass(frozen=True)
class BaydConfig:
    """Runtime configuration for ``bayd`` on one host."""

    listen_host: str = "127.0.0.1"
    listen_port: int = 9443
    box_name: str = ""
    env: str = "prod"
    state_dir: Path = DEFAULT_STATE_DIR
    receipts_dir: Path = DEFAULT_RECEIPTS_DIR
    forensics_dir: Path = DEFAULT_FORENSICS_DIR
    env_dir: Path = DEFAULT_ENV_DIR
    config_dir: Path = DEFAULT_CONFIG_DIR
    managed_label: str = MANAGED_LABEL
    stack: str = "bay"
    signing_public_key_b64: str | None = None
    authorized_signers: dict[str, str] = field(default_factory=dict)
    require_signed_manifests: bool = False
    box_private_key_b64: str | None = None
    bearer_token: str | None = None
    allowed_tailnet_devices: tuple[str, ...] = ()
    allow_insecure_no_auth: bool = False
    github_webhook_secrets: dict[str, str] = field(default_factory=dict)
    reconciler_config: ReconcilerConfig = field(default_factory=ReconcilerConfig)
    auto_rollback_on_failure: bool = True
    circuit_breaker_threshold: int = 3
    circuit_breaker_cooldown_seconds: int = 900
    max_log_lines: int = 200
    #: Seconds a changed container must stay up after the apply before it counts as good.
    #: A container that reports ``healthy`` does not wait.
    apply_settle_seconds: float = 3.0
    #: Seconds a stop waits for a running change. systemd kills bayd earlier when
    #: ``TimeoutStopSec`` of the unit is smaller.
    shutdown_grace_seconds: float = 900.0


def _reconciler_config_from_dict(raw: object) -> ReconcilerConfig:
    if not isinstance(raw, Mapping):
        return ReconcilerConfig()
    defaults = ReconcilerConfig()
    return ReconcilerConfig(
        canary_suffix=str(raw.get("canary_suffix", defaults.canary_suffix)),
        healthcheck_timeout=float(
            raw.get("healthcheck_timeout", defaults.healthcheck_timeout)
        ),
        healthcheck_poll=float(raw.get("healthcheck_poll", defaults.healthcheck_poll)),
        canary_settle_seconds=float(
            raw.get("canary_settle_seconds", defaults.canary_settle_seconds)
        ),
        stop_timeout=int(raw.get("stop_timeout", defaults.stop_timeout)),
        release_timeout=float(raw.get("release_timeout", defaults.release_timeout)),
        log_flush=frozenset(str(x) for x in (raw.get("log_flush") or ())),
        log_flush_unit=str(raw.get("log_flush_unit", defaults.log_flush_unit)),
        log_flush_timeout=float(raw.get("log_flush_timeout", defaults.log_flush_timeout)),
        log_flush_systemctl=str(
            raw.get("log_flush_systemctl", defaults.log_flush_systemctl)
        ),
    )


def config_from_dict(data: Mapping[str, Any]) -> BaydConfig:
    """Build a :class:`BaydConfig` from a parsed TOML or JSON dictionary."""
    raw_devices = data.get("allowed_tailnet_devices") or ()
    devices = (
        tuple(str(d) for d in raw_devices)
        if isinstance(raw_devices, list | tuple)
        else ()
    )
    raw_webhooks = data.get("github_webhook_secrets")
    webhook_secrets = (
        {str(k): str(v) for k, v in raw_webhooks.items()}
        if isinstance(raw_webhooks, Mapping)
        else {}
    )
    authorized_signers: dict[str, str] = {}
    raw_top_signers = data.get("authorized_signers")
    if isinstance(raw_top_signers, Mapping):
        for k, v in raw_top_signers.items():
            name = str(k).strip()
            pub = str(v).strip()
            if name and pub:
                authorized_signers[name] = pub
    raw_auth = data.get("auth")
    if isinstance(raw_auth, Mapping):
        raw_auth_signers = raw_auth.get("authorized_signers")
        if isinstance(raw_auth_signers, Mapping):
            for k, v in raw_auth_signers.items():
                name = str(k).strip()
                pub = str(v).strip()
                if name and pub:
                    authorized_signers[name] = pub
    pub_key = data.get("signing_public_key_b64")
    priv_key = data.get("box_private_key_b64")
    token = data.get("bearer_token")
    return BaydConfig(
        listen_host=str(data.get("listen_host") or "127.0.0.1"),
        listen_port=int(data.get("listen_port", 9443)),
        box_name=str(data.get("box_name") or ""),
        env=str(data.get("env") or "prod"),
        state_dir=Path(str(data.get("state_dir") or DEFAULT_STATE_DIR)),
        receipts_dir=Path(str(data.get("receipts_dir") or DEFAULT_RECEIPTS_DIR)),
        forensics_dir=Path(str(data.get("forensics_dir") or DEFAULT_FORENSICS_DIR)),
        env_dir=Path(str(data.get("env_dir") or DEFAULT_ENV_DIR)),
        config_dir=Path(str(data.get("config_dir") or DEFAULT_CONFIG_DIR)),
        managed_label=str(data.get("managed_label") or MANAGED_LABEL),
        stack=str(data.get("stack") or "bay"),
        signing_public_key_b64=str(pub_key) if pub_key else None,
        authorized_signers=authorized_signers,
        require_signed_manifests=bool(data.get("require_signed_manifests", False)),
        box_private_key_b64=str(priv_key) if priv_key else None,
        bearer_token=str(token) if token else None,
        allowed_tailnet_devices=devices,
        allow_insecure_no_auth=bool(data.get("allow_insecure_no_auth", False)),
        github_webhook_secrets=webhook_secrets,
        reconciler_config=_reconciler_config_from_dict(data.get("reconciler")),
        auto_rollback_on_failure=bool(data.get("auto_rollback_on_failure", True)),
        circuit_breaker_threshold=max(1, int(data.get("circuit_breaker_threshold", 3))),
        circuit_breaker_cooldown_seconds=max(
            1, int(data.get("circuit_breaker_cooldown_seconds", 900))
        ),
        max_log_lines=max(1, int(data.get("max_log_lines", 200))),
        apply_settle_seconds=max(0.0, float(data.get("apply_settle_seconds", 3.0))),
        shutdown_grace_seconds=max(0.0, float(data.get("shutdown_grace_seconds", 900.0))),
    )


def load_config(path: str | Path) -> BaydConfig:
    """Load ``BaydConfig`` from a TOML or JSON file."""
    cfg_path = Path(path)
    text = cfg_path.read_text(encoding="utf-8")
    if cfg_path.suffix.lower() == ".json":
        parsed = json.loads(text)
    else:
        parsed = tomllib.loads(text)
    if not isinstance(parsed, Mapping):
        raise ValueError(f"config file {cfg_path} must decode to a mapping")
    return config_from_dict(parsed)
