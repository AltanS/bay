"""Typed intermediate representation (IR) for Bay v3 host manifests.

All models are immutable (frozen dataclasses) with deterministic ``to_dict()``
and ``from_dict()`` JSON round-tripping. Reuses :class:`bay_reconcile.models.ContainerSpec`
directly so v3 manifests compile straight into the existing reconciler core.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Self

from bay_reconcile.models import ContainerSpec, ContainerType, healthcheck_to_sdk

SCHEMA_VERSION = 3

AccessMode = Literal["public", "vpn", "tailnet"]
EgressPolicy = Literal["drop", "reject"]

_VALID_CONTAINER_TYPES: frozenset[str] = frozenset({"service", "accessory", "infra"})
_VALID_ACCESS_MODES: frozenset[str] = frozenset({"public", "vpn", "tailnet"})
_VALID_EGRESS_POLICIES: frozenset[str] = frozenset({"drop", "reject"})


def render_env_file(values: Mapping[str, str]) -> str:
    """Render env key/values deterministically as ``KEY=VALUE`` lines.

    Keys are sorted lexicographically so the rendered bytes and SHA-256 digest
    are stable across Python runs and host architectures.
    """
    lines = [f"{key}={values[key]}" for key in sorted(values)]
    return ("\n".join(lines) + "\n") if lines else ""


def compute_env_sha256(values: Mapping[str, str]) -> str:
    """Compute a non-reversible SHA-256 hex digest over rendered env bytes."""
    rendered = render_env_file(values).encode("utf-8")
    return hashlib.sha256(rendered).hexdigest()


def _str_tuple(raw: object) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, list | tuple):
        return tuple(str(item) for item in raw)
    raise ValueError(f"expected list or tuple of strings, got {type(raw).__name__}")


def _str_tuple_or(raw: object, default: tuple[str, ...]) -> tuple[str, ...]:
    """``default`` only when ``raw`` is absent (None); an explicit empty list stays empty."""
    return default if raw is None else _str_tuple(raw)


def _int_tuple(raw: object) -> tuple[int, ...]:
    if raw is None:
        return ()
    if isinstance(raw, list | tuple):
        out: list[int] = []
        for item in raw:
            if isinstance(item, bool) or not isinstance(item, int):
                raise ValueError(f"expected int, got {item!r}")
            out.append(item)
        return tuple(out)
    raise ValueError(f"expected list or tuple of ints, got {type(raw).__name__}")


def _int_tuple_or(raw: object, default: tuple[int, ...]) -> tuple[int, ...]:
    """``default`` only when ``raw`` is absent (None); an explicit empty list stays empty."""
    return default if raw is None else _int_tuple(raw)


def _str_dict(raw: object) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError(f"expected mapping, got {type(raw).__name__}")
    return {str(k): str(v) for k, v in raw.items()}


def _cmd_to_json(value: str | Sequence[str] | None) -> str | list[str] | None:
    if value is None or isinstance(value, str):
        return value
    return [str(part) for part in value]


def _cmd_from_json(value: object) -> str | tuple[str, ...] | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, list | tuple):
        return tuple(str(part) for part in value)
    raise ValueError(f"expected string or sequence of strings, got {type(value).__name__}")


def container_spec_to_dict(spec: ContainerSpec) -> dict[str, Any]:
    """Serialize a :class:`bay_reconcile.models.ContainerSpec` to JSON-safe dict."""
    return {
        "name": spec.name,
        "image": spec.image,
        "type": spec.type,
        "config_hash": spec.config_hash,
        "env": {str(k): str(v) for k, v in spec.env.items()},
        "volumes": [str(v) for v in spec.volumes],
        "networks": [str(n) for n in spec.networks],
        "network_mode": spec.network_mode,
        "ports": [str(p) for p in spec.ports],
        "command": _cmd_to_json(spec.command),
        "entrypoint": _cmd_to_json(spec.entrypoint),
        "user": spec.user,
        "restart_policy": spec.restart_policy,
        "mem_limit": spec.mem_limit,
        "memswap_limit": spec.memswap_limit,
        "nano_cpus": spec.nano_cpus,
        "shm_size": spec.shm_size,
        "dns": [str(d) for d in spec.dns],
        "network_ips": {str(k): str(v) for k, v in spec.network_ips.items()},
        "cap_drop": [str(c) for c in spec.cap_drop],
        "security_opt": [str(s) for s in spec.security_opt],
        "cap_add": [str(c) for c in spec.cap_add],
        "read_only": bool(spec.read_only),
        "tmpfs": [str(t) for t in spec.tmpfs],
        "labels": {str(k): str(v) for k, v in spec.labels.items()},
        "healthcheck": dict(spec.healthcheck) if spec.healthcheck is not None else None,
        "log_driver": spec.log_driver,
        "log_options": (
            {str(k): str(v) for k, v in spec.log_options.items()}
            if spec.log_options is not None
            else None
        ),
        "zero_downtime": bool(spec.zero_downtime),
        "build": bool(spec.build),
        "release": _cmd_to_json(spec.release),
        "env_file_change": (
            dict(spec.env_file_change) if spec.env_file_change is not None else None
        ),
    }


def _parse_optional_int(raw: object, field_name: str) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"{field_name} must be an integer, got {raw!r}")
    return raw


def _parse_shm_size(raw: object) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(f"shm_size must be int or size string, got {raw!r}")
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        text = raw.strip().lower()
        units = {"b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}
        if text[-1:] in units:
            return int(text[:-1]) * units[text[-1]]
        return int(text)
    raise ValueError(f"shm_size must be int or size string, got {raw!r}")


def container_spec_from_dict(data: Mapping[str, Any]) -> ContainerSpec:
    """Deserialize a dict into a :class:`bay_reconcile.models.ContainerSpec`."""
    raw_type = str(data["type"])
    if raw_type not in _VALID_CONTAINER_TYPES:
        raise ValueError(f"invalid container type {raw_type!r}")
    ctype: ContainerType = raw_type  # type: ignore[assignment]

    nano_cpus = _parse_optional_int(data.get("nano_cpus"), "nano_cpus")
    if nano_cpus is None and data.get("cpus") is not None:
        raw_cpus = data["cpus"]
        if isinstance(raw_cpus, bool) or not isinstance(raw_cpus, int | float):
            raise ValueError(f"cpus must be numeric, got {raw_cpus!r}")
        nano_cpus = round(float(raw_cpus) * 1e9)

    raw_hc = data.get("healthcheck")
    healthcheck: dict[str, Any] | None = None
    if raw_hc is not None:
        if not isinstance(raw_hc, Mapping):
            raise ValueError("healthcheck must be a mapping")
        healthcheck = healthcheck_to_sdk(raw_hc)

    raw_log_opts = data.get("log_options")
    log_options: dict[str, str] | None = (
        _str_dict(raw_log_opts) if raw_log_opts is not None else None
    )

    raw_efc = data.get("env_file_change")
    env_file_change: dict[str, object] | None = None
    if raw_efc is not None:
        if not isinstance(raw_efc, Mapping):
            raise ValueError("env_file_change must be a mapping")
        env_file_change = dict(raw_efc)

    return ContainerSpec(
        name=str(data["name"]),
        image=str(data["image"]),
        type=ctype,
        config_hash=str(data["config_hash"]),
        env=_str_dict(data.get("env")),
        volumes=_str_tuple(data.get("volumes")),
        networks=_str_tuple(data.get("networks")),
        network_mode=str(data["network_mode"]) if data.get("network_mode") is not None else None,
        ports=_str_tuple(data.get("ports")),
        command=_cmd_from_json(data.get("command")),
        entrypoint=_cmd_from_json(data.get("entrypoint")),
        user=str(data["user"]) if data.get("user") is not None else None,
        restart_policy=str(data.get("restart_policy") or "unless-stopped"),
        mem_limit=str(data["mem_limit"]) if data.get("mem_limit") is not None else None,
        memswap_limit=(
            str(data["memswap_limit"]) if data.get("memswap_limit") is not None else None
        ),
        nano_cpus=nano_cpus,
        shm_size=_parse_shm_size(data.get("shm_size")),
        dns=_str_tuple(data.get("dns")),
        network_ips=_str_dict(data.get("network_ips")),
        cap_drop=_str_tuple(data.get("cap_drop")),
        security_opt=_str_tuple(data.get("security_opt")),
        cap_add=_str_tuple(data.get("cap_add")),
        read_only=bool(data.get("read_only", False)),
        tmpfs=_str_tuple(data.get("tmpfs")),
        labels=_str_dict(data.get("labels")),
        healthcheck=healthcheck,
        log_driver=str(data["log_driver"]) if data.get("log_driver") is not None else None,
        log_options=log_options,
        zero_downtime=bool(data.get("zero_downtime", False)),
        build=bool(data.get("build", False)),
        release=_cmd_from_json(data.get("release")),
        env_file_change=env_file_change,
    )


@dataclass(frozen=True)
class EnvFileSpec:
    """Environment file specification for one service.

    Supports either ``plaintext`` key/value pairs or a per-box
    ``encrypted_box_payload`` (X25519 + AES-256-GCM sealed envelope) so the
    controller never transmits raw secrets when per-box keys are enabled.
    """

    service: str
    path: str
    mode: str = "0600"
    sha256: str = ""
    plaintext: dict[str, str] = field(default_factory=dict)
    encrypted_box_payload: dict[str, str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "service": self.service,
            "path": self.path,
            "mode": self.mode,
            "sha256": self.sha256,
            "plaintext": dict(self.plaintext),
            "encrypted_box_payload": (
                dict(self.encrypted_box_payload)
                if self.encrypted_box_payload is not None
                else None
            ),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        raw_enc = data.get("encrypted_box_payload")
        return cls(
            service=str(data["service"]),
            path=str(data["path"]),
            mode=str(data.get("mode") or "0600"),
            sha256=str(data.get("sha256") or ""),
            plaintext=_str_dict(data.get("plaintext")),
            encrypted_box_payload=_str_dict(raw_enc) if raw_enc is not None else None,
        )


@dataclass(frozen=True)
class ConfigFileSpec:
    """Declarative host configuration file mounted by a service or infra unit."""

    path: str
    content: str
    service: str = ""
    mode: str = "0644"
    sha256: str = ""
    owner: str = ""

    def __post_init__(self) -> None:
        if not self.sha256:
            object.__setattr__(
                self, "sha256", hashlib.sha256(self.content.encode("utf-8")).hexdigest()
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "service": self.service,
            "path": self.path,
            "content": self.content,
            "mode": self.mode,
            "sha256": self.sha256,
            "owner": self.owner,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        content = str(data.get("content") or "")
        return cls(
            service=str(data.get("service") or ""),
            path=str(data["path"]),
            content=content,
            mode=str(data.get("mode") or "0644"),
            sha256=str(
                data.get("sha256") or hashlib.sha256(content.encode("utf-8")).hexdigest()
            ),
            owner=str(data.get("owner") or ""),
        )


@dataclass(frozen=True)
class BackendTarget:
    """One upstream backend target for a Traefik route (local or Tailnet peer)."""

    url: str
    box: str = ""
    weight: int = 1
    health_path: str = ""
    health_interval: str = "10s"
    health_timeout: str = "3s"

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "box": self.box,
            "weight": self.weight,
            "health_path": self.health_path,
            "health_interval": self.health_interval,
            "health_timeout": self.health_timeout,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        return cls(
            url=str(data["url"]),
            box=str(data.get("box") or ""),
            weight=int(data.get("weight", 1)),
            health_path=str(data.get("health_path") or ""),
            health_interval=str(data.get("health_interval") or "10s"),
            health_timeout=str(data.get("health_timeout") or "3s"),
        )


@dataclass(frozen=True)
class TraefikRouteSpec:
    """Declarative HTTP route compiled into Traefik v3 HTTP provider JSON."""

    domain: str
    path_prefix: str = "/"
    service_name: str = ""
    backends: tuple[BackendTarget, ...] = ()
    access: AccessMode = "public"
    entrypoints: tuple[str, ...] = ("websecure",)
    middlewares: tuple[str, ...] = ()
    tls_certresolver: str | None = "letsencrypt"
    passkey_auth: bool = False
    passkey_forward_url: str = ""
    vpn_allowlist: tuple[str, ...] = ()
    health_path: str = ""
    priority: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "path_prefix": self.path_prefix,
            "service_name": self.service_name,
            "backends": [b.to_dict() for b in self.backends],
            "access": self.access,
            "entrypoints": list(self.entrypoints),
            "middlewares": list(self.middlewares),
            "tls_certresolver": self.tls_certresolver,
            "passkey_auth": self.passkey_auth,
            "passkey_forward_url": self.passkey_forward_url,
            "vpn_allowlist": list(self.vpn_allowlist),
            "health_path": self.health_path,
            "priority": self.priority,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        raw_access = str(data.get("access") or "public")
        if raw_access not in _VALID_ACCESS_MODES:
            raise ValueError(f"invalid access mode {raw_access!r}")
        access: AccessMode = raw_access  # type: ignore[assignment]
        raw_backends = data.get("backends") or ()
        backends = tuple(BackendTarget.from_dict(b) for b in raw_backends)
        raw_prio = data.get("priority")
        return cls(
            domain=str(data["domain"]),
            path_prefix=str(data.get("path_prefix") or "/"),
            service_name=str(data.get("service_name") or ""),
            backends=backends,
            access=access,
            entrypoints=_str_tuple_or(data.get("entrypoints"), ("websecure",)),
            middlewares=_str_tuple(data.get("middlewares")),
            tls_certresolver=(
                str(data["tls_certresolver"])
                if data.get("tls_certresolver") is not None
                else None
            ),
            passkey_auth=bool(data.get("passkey_auth", False)),
            passkey_forward_url=str(data.get("passkey_forward_url") or ""),
            vpn_allowlist=_str_tuple(data.get("vpn_allowlist")),
            health_path=str(data.get("health_path") or ""),
            priority=_parse_optional_int(raw_prio, "priority"),
        )


@dataclass(frozen=True)
class EgressRuleSpec:
    """Per-service outbound firewall policy (compiled into nftables rules)."""

    service: str
    network: str = ""
    source_ip: str = ""
    allow_cidrs: tuple[str, ...] = ()
    allow_domains: tuple[str, ...] = ()
    allow_ports: tuple[int, ...] = (443,)
    protocol: str = "tcp"
    default_policy: EgressPolicy = "drop"

    def to_dict(self) -> dict[str, Any]:
        return {
            "service": self.service,
            "network": self.network,
            "source_ip": self.source_ip,
            "allow_cidrs": list(self.allow_cidrs),
            "allow_domains": list(self.allow_domains),
            "allow_ports": list(self.allow_ports),
            "protocol": self.protocol,
            "default_policy": self.default_policy,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        raw_policy = str(data.get("default_policy") or "drop")
        if raw_policy not in _VALID_EGRESS_POLICIES:
            raise ValueError(f"invalid egress default_policy {raw_policy!r}")
        default_policy: EgressPolicy = raw_policy  # type: ignore[assignment]
        return cls(
            service=str(data["service"]),
            network=str(data.get("network") or ""),
            source_ip=str(data.get("source_ip") or ""),
            allow_cidrs=_str_tuple(data.get("allow_cidrs")),
            allow_domains=_str_tuple(data.get("allow_domains")),
            # [] closes every port. The default would open 443 against the operator's word.
            allow_ports=_int_tuple_or(data.get("allow_ports"), (443,)),
            protocol=str(data.get("protocol") or "tcp"),
            default_policy=default_policy,
        )


@dataclass(frozen=True)
class JobSpec:
    """Scheduled host/container job specification (systemd timer + unit)."""

    name: str
    schedule: str
    command: str
    service: str = ""
    container: str = ""
    user: str = "root"
    timeout_seconds: int = 3600
    enabled: bool = True
    env: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "schedule": self.schedule,
            "command": self.command,
            "service": self.service,
            "container": self.container,
            "user": self.user,
            "timeout_seconds": self.timeout_seconds,
            "enabled": self.enabled,
            "env": dict(self.env),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        return cls(
            name=str(data["name"]),
            schedule=str(data["schedule"]),
            command=str(data["command"]),
            service=str(data.get("service") or ""),
            container=str(data.get("container") or ""),
            user=str(data.get("user") or "root"),
            timeout_seconds=int(data.get("timeout_seconds", 3600)),
            enabled=bool(data.get("enabled", True)),
            env=_str_dict(data.get("env")),
        )


def _default_retention() -> dict[str, int]:
    return {"daily": 7, "weekly": 4, "monthly": 6}


@dataclass(frozen=True)
class BackupTargetSpec:
    """Declarative backup target (supports PITR WAL archiving + restore tests)."""

    name: str
    kind: str
    container: str = ""
    databases: tuple[str, ...] = ()
    schedule: str = "daily"
    retention: dict[str, int] = field(default_factory=_default_retention)
    # Unused since bay.toml `pitr` (the backup role ships WAL itself, see
    # docs/backups.md). Kept so that a bayd on a running box still reads
    # manifests that carry them.
    pitr_wal_enabled: bool = False
    wal_archive_bucket: str = ""
    restore_test_schedule: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "container": self.container,
            "databases": list(self.databases),
            "schedule": self.schedule,
            "retention": {str(k): int(v) for k, v in self.retention.items()},
            "pitr_wal_enabled": self.pitr_wal_enabled,
            "wal_archive_bucket": self.wal_archive_bucket,
            "restore_test_schedule": self.restore_test_schedule,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        raw_ret = data.get("retention")
        retention: dict[str, int]
        if isinstance(raw_ret, Mapping):
            retention = {str(k): int(v) for k, v in raw_ret.items()}
        else:
            retention = _default_retention()
        return cls(
            name=str(data["name"]),
            kind=str(data["kind"]),
            container=str(data.get("container") or ""),
            databases=_str_tuple(data.get("databases")),
            schedule=str(data.get("schedule") or "daily"),
            retention=retention,
            pitr_wal_enabled=bool(data.get("pitr_wal_enabled", False)),
            wal_archive_bucket=str(data.get("wal_archive_bucket") or ""),
            restore_test_schedule=str(data.get("restore_test_schedule") or ""),
        )


@dataclass(frozen=True)
class LogArchiveSpec:
    """Container log archiving specification."""

    service: str
    container: str = ""
    bucket: str = ""
    prefix: str = ""
    schedule: str = "hourly"
    retention_days: int = 30
    flush_on_recreate: bool = True

    def __post_init__(self) -> None:
        if not self.container:
            object.__setattr__(self, "container", self.service)

    def to_dict(self) -> dict[str, Any]:
        return {
            "service": self.service,
            "container": self.container,
            "bucket": self.bucket,
            "prefix": self.prefix,
            "schedule": self.schedule,
            "retention_days": self.retention_days,
            "flush_on_recreate": self.flush_on_recreate,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        service = str(data["service"])
        return cls(
            service=service,
            container=str(data.get("container") or service),
            bucket=str(data.get("bucket") or ""),
            prefix=str(data.get("prefix") or ""),
            schedule=str(data.get("schedule") or "hourly"),
            retention_days=int(data.get("retention_days", 30)),
            flush_on_recreate=bool(data.get("flush_on_recreate", True)),
        )


@dataclass(frozen=True)
class BuildTargetSpec:
    """Declarative on-host image build target (replaces rebuild.sh config)."""

    service: str
    repo: str
    branch: str = "main"
    strategy: str = "dockerfile"
    dockerfile: str = "Dockerfile"
    context: str = "."
    image_repo: str = ""
    track: str = "branch"
    held_toml_hash: str = ""
    siblings: tuple[str, ...] = ()
    webhook_secret_ref: str = ""
    zero_downtime: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "service": self.service,
            "repo": self.repo,
            "branch": self.branch,
            "strategy": self.strategy,
            "dockerfile": self.dockerfile,
            "context": self.context,
            "image_repo": self.image_repo,
            "track": self.track,
            "held_toml_hash": self.held_toml_hash,
            "siblings": list(self.siblings),
            "webhook_secret_ref": self.webhook_secret_ref,
            "zero_downtime": self.zero_downtime,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        return cls(
            service=str(data["service"]),
            repo=str(data["repo"]),
            branch=str(data.get("branch") or "main"),
            strategy=str(data.get("strategy") or "dockerfile"),
            dockerfile=str(data.get("dockerfile") or "Dockerfile"),
            context=str(data.get("context") or "."),
            image_repo=str(data.get("image_repo") or ""),
            track=str(data.get("track") or "branch"),
            held_toml_hash=str(data.get("held_toml_hash") or ""),
            siblings=_str_tuple(data.get("siblings")),
            webhook_secret_ref=str(data.get("webhook_secret_ref") or ""),
            zero_downtime=bool(data.get("zero_downtime", True)),
        )


@dataclass(frozen=True)
class PolicySpec:
    """Autonomous safety and rollback policy for bayd and operator agents."""

    auto_allowed_risks: tuple[str, ...] = ("low",)
    require_human_approval: tuple[str, ...] = ("high", "critical")
    max_auto_blast_radius: int = 3
    allow_agent_rollback: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "auto_allowed_risks": list(self.auto_allowed_risks),
            "require_human_approval": list(self.require_human_approval),
            "max_auto_blast_radius": self.max_auto_blast_radius,
            "allow_agent_rollback": self.allow_agent_rollback,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        # An explicit [] is a decision, not a missing value: no risk level is
        # auto-allowed. Falling back to the default there would fail open, and
        # would change the canonical bytes a signed manifest is verified over.
        return cls(
            auto_allowed_risks=_str_tuple_or(data.get("auto_allowed_risks"), ("low",)),
            require_human_approval=_str_tuple_or(
                data.get("require_human_approval"), ("high", "critical")
            ),
            max_auto_blast_radius=int(data.get("max_auto_blast_radius", 3)),
            allow_agent_rollback=bool(data.get("allow_agent_rollback", True)),
        )


@dataclass(frozen=True)
class HostManifest:
    """Complete desired-state manifest compiled for one Bay v3 host."""

    schema_version: int = SCHEMA_VERSION
    manifest_id: str = ""
    fleet_name: str = ""
    box_name: str = ""
    env: str = "prod"
    fleet_commit: str = ""
    compiled_at: str = ""
    bay_version: str = "3.0.0"
    containers: tuple[ContainerSpec, ...] = ()
    env_files: tuple[EnvFileSpec, ...] = ()
    config_files: tuple[ConfigFileSpec, ...] = ()
    traefik_routes: tuple[TraefikRouteSpec, ...] = ()
    egress_rules: tuple[EgressRuleSpec, ...] = ()
    jobs: tuple[JobSpec, ...] = ()
    backups: tuple[BackupTargetSpec, ...] = ()
    log_archives: tuple[LogArchiveSpec, ...] = ()
    build_targets: tuple[BuildTargetSpec, ...] = ()
    policy: PolicySpec = field(default_factory=PolicySpec)
    signature: str | None = None
    signer_key_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "manifest_id": self.manifest_id,
            "fleet_name": self.fleet_name,
            "box_name": self.box_name,
            "env": self.env,
            "fleet_commit": self.fleet_commit,
            "compiled_at": self.compiled_at,
            "bay_version": self.bay_version,
            "containers": [container_spec_to_dict(c) for c in self.containers],
            "env_files": [e.to_dict() for e in self.env_files],
            "config_files": [cf.to_dict() for cf in self.config_files],
            "traefik_routes": [r.to_dict() for r in self.traefik_routes],
            "egress_rules": [er.to_dict() for er in self.egress_rules],
            "jobs": [j.to_dict() for j in self.jobs],
            "backups": [b.to_dict() for b in self.backups],
            "log_archives": [la.to_dict() for la in self.log_archives],
            "build_targets": [bt.to_dict() for bt in self.build_targets],
            "policy": self.policy.to_dict(),
            "signature": self.signature,
            "signer_key_id": self.signer_key_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        version = int(data.get("schema_version", SCHEMA_VERSION))
        if version != SCHEMA_VERSION:
            raise ValueError(
                f"unsupported manifest schema_version {version!r} (expected {SCHEMA_VERSION})"
            )
        raw_policy = data.get("policy")
        policy = (
            PolicySpec.from_dict(raw_policy)
            if isinstance(raw_policy, Mapping)
            else PolicySpec()
        )
        return cls(
            schema_version=version,
            manifest_id=str(data.get("manifest_id") or ""),
            fleet_name=str(data.get("fleet_name") or ""),
            box_name=str(data.get("box_name") or ""),
            env=str(data.get("env") or "prod"),
            fleet_commit=str(data.get("fleet_commit") or ""),
            compiled_at=str(data.get("compiled_at") or ""),
            bay_version=str(data.get("bay_version") or "3.0.0"),
            containers=tuple(
                container_spec_from_dict(c) for c in (data.get("containers") or ())
            ),
            env_files=tuple(EnvFileSpec.from_dict(e) for e in (data.get("env_files") or ())),
            config_files=tuple(
                ConfigFileSpec.from_dict(cf) for cf in (data.get("config_files") or ())
            ),
            traefik_routes=tuple(
                TraefikRouteSpec.from_dict(r) for r in (data.get("traefik_routes") or ())
            ),
            egress_rules=tuple(
                EgressRuleSpec.from_dict(er) for er in (data.get("egress_rules") or ())
            ),
            jobs=tuple(JobSpec.from_dict(j) for j in (data.get("jobs") or ())),
            backups=tuple(BackupTargetSpec.from_dict(b) for b in (data.get("backups") or ())),
            log_archives=tuple(
                LogArchiveSpec.from_dict(la) for la in (data.get("log_archives") or ())
            ),
            build_targets=tuple(
                BuildTargetSpec.from_dict(bt) for bt in (data.get("build_targets") or ())
            ),
            policy=policy,
            signature=str(data["signature"]) if data.get("signature") is not None else None,
            signer_key_id=(
                str(data["signer_key_id"]) if data.get("signer_key_id") is not None else None
            ),
        )

    def to_json(self, *, indent: int | None = None) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True)

    @classmethod
    def from_json(cls, payload: str) -> Self:
        raw = json.loads(payload)
        if not isinstance(raw, Mapping):
            raise ValueError("manifest JSON must decode to an object")
        return cls.from_dict(raw)
