"""Bay v3 manifest compiler and v2-compatible spec hash computation.

``compile_spec_hash`` matches ``bay_filters.bay_spec_hash`` semantics exactly
so existing Bay v2 containers adopt into Bay v3 with ``NoOp`` (zero restarts).
``compile_box_manifest`` turns declarative fleet/project dictionaries + resolved
secrets into a ready-to-apply (and optionally per-box encrypted & Ed25519
signed) :class:`bay_spec.models.HostManifest`, automatically generating cross-box
HA Traefik backends for multi-box or multi-replica services.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from bay_reconcile.models import ContainerSpec, ContainerType
from bay_reconcile.observe import HASH_LABEL, LEGACY_HASH_LABEL, MANAGED_LABEL, STACK_LABEL

from .models import (
    AccessMode,
    BackendTarget,
    BackupTargetSpec,
    BuildTargetSpec,
    ConfigFileSpec,
    EgressRuleSpec,
    EnvFileSpec,
    HostManifest,
    JobSpec,
    LogArchiveSpec,
    PolicySpec,
    TraefikRouteSpec,
    compute_env_sha256,
)
from .secrets import encrypt_secrets_for_box
from .signing import sign_manifest

#: Keys excluded by ``bay_filters.bay_spec_hash`` (must remain identical for v2 NoOp adoption).
_HASH_EXCLUDED_KEYS: frozenset[str] = frozenset(
    {"type", "build", "zero_downtime", "health_check_timeout", "env_file", "release"}
)


def _spec_to_hashable_dict(spec: ContainerSpec) -> dict[str, Any]:
    """Convert a ``ContainerSpec`` into the canonical dict shape hashed by ``bay_spec_hash``."""
    out: dict[str, Any] = {
        "name": spec.name,
        "image": spec.image,
        "restart_policy": spec.restart_policy,
    }
    if spec.env:
        out["env"] = dict(spec.env)
    if spec.volumes:
        out["volumes"] = list(spec.volumes)
    if spec.networks:
        out["networks"] = list(spec.networks)
    if spec.network_mode:
        out["network_mode"] = spec.network_mode
    if spec.ports:
        out["ports"] = list(spec.ports)
    if spec.command is not None:
        out["command"] = (
            spec.command if isinstance(spec.command, str) else list(spec.command)
        )
    if spec.entrypoint is not None:
        out["entrypoint"] = (
            spec.entrypoint if isinstance(spec.entrypoint, str) else list(spec.entrypoint)
        )
    if spec.user is not None:
        out["user"] = spec.user
    if spec.mem_limit is not None:
        out["mem_limit"] = spec.mem_limit
    if spec.memswap_limit is not None:
        out["memswap_limit"] = spec.memswap_limit
    if spec.nano_cpus is not None:
        out["cpus"] = spec.nano_cpus / 1e9
    if spec.shm_size is not None:
        out["shm_size"] = spec.shm_size
    if spec.dns:
        out["dns"] = list(spec.dns)
    if spec.network_ips:
        out["network_ips"] = dict(spec.network_ips)
    if spec.cap_drop:
        out["cap_drop"] = list(spec.cap_drop)
    if spec.cap_add:
        out["cap_add"] = list(spec.cap_add)
    if spec.security_opt:
        out["security_opt"] = list(spec.security_opt)
    if spec.read_only:
        out["read_only"] = True
    if spec.tmpfs:
        out["tmpfs"] = list(spec.tmpfs)
    if spec.healthcheck is not None:
        out["healthcheck"] = dict(spec.healthcheck)
    if spec.log_driver is not None:
        out["log_driver"] = spec.log_driver
    if spec.log_options is not None:
        out["log_options"] = dict(spec.log_options)
    out["labels"] = dict(spec.labels)
    return out


def compile_spec_hash(
    spec: ContainerSpec | Mapping[str, Any],
    env_digest: str = "",
) -> str:
    """Compute the exact canonical SHA-256 config hash matching ``bay_filters.bay_spec_hash``.

    Accepts either a :class:`ContainerSpec` or a raw v2 inventory dict. When
    ``env_digest`` is falsy it is omitted, producing the identical hash to
    ``bay_spec_hash(spec, None)``.
    """
    raw: Mapping[str, Any] = (
        spec if isinstance(spec, Mapping) else _spec_to_hashable_dict(spec)
    )
    raw_labels = raw.get("labels")
    labels = {
        k: v
        for k, v in (raw_labels.items() if isinstance(raw_labels, Mapping) else ())
        if k not in (HASH_LABEL, LEGACY_HASH_LABEL)
    }
    stable: dict[str, Any] = {
        k: v
        for k, v in raw.items()
        if k not in _HASH_EXCLUDED_KEYS and k != "labels"
    }
    stable["labels"] = labels
    if env_digest:
        stable["__env_digest__"] = env_digest
    serialized = json.dumps(stable, sort_keys=True, default=str)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _now_rfc3339() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _backend_url(host: str, port: int, scheme: str = "http") -> str:
    return f"{scheme}://{host}:{port}"


def _access_mode(service: str, raw: object) -> AccessMode | None:
    """The access mode of a route, or None for ``internal``, which has no route.

    An unknown mode raises. It used to become ``public``, so a typo, or a mode
    that v3 cannot enforce (``password``), opened the service to everyone.
    """
    mode = "public" if raw is None else str(raw)
    if mode == "internal":
        return None
    if mode not in ("public", "vpn", "tailnet"):
        raise ValueError(
            f"{service!r}: access mode {mode!r} is not supported"
            " (use public, vpn, tailnet or internal)"
        )
    return mode  # type: ignore[return-value]


def compile_box_manifest(
    *,
    fleet_name: str,
    box_name: str,
    env: str,
    projects: Sequence[Mapping[str, Any]],
    boxes: Mapping[str, Mapping[str, Any]] | None = None,
    secrets: Mapping[str, Mapping[str, str]] | None = None,
    fleet_commit: str = "",
    bay_version: str = "3.0.0",
    compiled_at: str | None = None,
    manifest_id: str | None = None,
    env_dir: str = "/etc/bay/env",
    box_public_key_b64: str | None = None,
    signing_private_key_b64: str | None = None,
    signer_key_id: str = "",
    policy: PolicySpec | None = None,
) -> HostManifest:
    """Compile parsed fleet & project definitions into a ``HostManifest`` for ``box_name``.

    Supports multi-box HA services (``boxes = ["eu1", "eu2"]``) and multi-replica
    services (``replicas >= 2``) by generating local container specs plus cross-box
    Traefik HA backends pointing to both local replicas and Tailnet peer boxes.
    """
    box_map = boxes or {}
    secrets_map = secrets or {}

    containers: list[ContainerSpec] = []
    env_files: list[EnvFileSpec] = []
    config_files: list[ConfigFileSpec] = []
    traefik_routes: list[TraefikRouteSpec] = []
    egress_rules: list[EgressRuleSpec] = []
    jobs: list[JobSpec] = []
    backups: list[BackupTargetSpec] = []
    log_archives: list[LogArchiveSpec] = []
    build_targets: list[BuildTargetSpec] = []

    for project in projects:
        target_boxes = [str(b) for b in (project.get("boxes") or ())]
        if not target_boxes and project.get("box"):
            target_boxes = [str(project["box"])]
        if target_boxes and box_name not in target_boxes:
            continue

        svc_name = str(project["name"])
        image = str(project["image"])
        raw_ctype = str(project.get("type") or "service")
        ctype: ContainerType = (
            raw_ctype  # type: ignore[assignment]
            if raw_ctype in ("service", "accessory", "infra")
            else "service"
        )
        replicas = max(1, int(project.get("replicas", 1)))
        backend_port = int(project.get("port") or project.get("backend_port") or 8080)
        backend_scheme = str(project.get("backend_scheme") or "http")
        health_path = str(project.get("health_path") or "")

        # Merge inline env with per-service resolved secrets
        inline_env = {str(k): str(v) for k, v in (project.get("env") or {}).items()}
        service_secrets = {
            str(k): str(v) for k, v in (secrets_map.get(svc_name) or {}).items()
        }
        merged_env = {**inline_env, **service_secrets}
        env_digest = compute_env_sha256(merged_env) if merged_env else ""

        if merged_env:
            env_path = str(project.get("env_path") or f"{env_dir.rstrip('/')}/{svc_name}.env")
            if box_public_key_b64:
                enc_payload = encrypt_secrets_for_box(merged_env, box_public_key_b64, box_name)
                env_files.append(
                    EnvFileSpec(
                        service=svc_name,
                        path=env_path,
                        mode=str(project.get("env_mode") or "0600"),
                        sha256=env_digest,
                        plaintext={},
                        encrypted_box_payload=enc_payload,
                    )
                )
            else:
                env_files.append(
                    EnvFileSpec(
                        service=svc_name,
                        path=env_path,
                        mode=str(project.get("env_mode") or "0600"),
                        sha256=env_digest,
                        plaintext=merged_env,
                        encrypted_box_payload=None,
                    )
                )

        # Build ContainerSpecs (single or multi-replica)
        replica_names: list[str] = (
            [svc_name] if replicas == 1 else [f"{svc_name}-{i}" for i in range(1, replicas + 1)]
        )
        raw_labels = {str(k): str(v) for k, v in (project.get("labels") or {}).items()}
        base_labels = {
            MANAGED_LABEL: "true",
            STACK_LABEL: fleet_name or "bay",
            **raw_labels,
        }
        # Avoid leaking secret env into container spec dict when per-box encryption is enabled
        spec_env = {} if box_public_key_b64 else merged_env
        networks = tuple(str(n) for n in (project.get("networks") or ("services",)))
        volumes = tuple(str(v) for v in (project.get("volumes") or ()))
        ports = tuple(str(p) for p in (project.get("ports") or ()))
        raw_cpus = project.get("cpus")
        nano_cpus = (
            round(float(raw_cpus) * 1e9)
            if isinstance(raw_cpus, int | float) and not isinstance(raw_cpus, bool)
            else None
        )

        for cname in replica_names:
            pre_spec = ContainerSpec(
                name=cname,
                image=image,
                type=ctype,
                config_hash="",
                env=spec_env,
                volumes=volumes,
                networks=networks,
                network_mode=project.get("network_mode"),
                ports=ports,
                command=project.get("command"),
                entrypoint=project.get("entrypoint"),
                user=project.get("user"),
                restart_policy=str(project.get("restart_policy") or "unless-stopped"),
                mem_limit=project.get("mem_limit"),
                memswap_limit=project.get("memswap_limit"),
                nano_cpus=nano_cpus,
                shm_size=project.get("shm_size"),
                dns=tuple(str(d) for d in (project.get("dns") or ())),
                network_ips={
                    str(k): str(v) for k, v in (project.get("network_ips") or {}).items()
                },
                cap_drop=tuple(str(c) for c in (project.get("cap_drop") or ())),
                security_opt=tuple(str(s) for s in (project.get("security_opt") or ())),
                cap_add=tuple(str(c) for c in (project.get("cap_add") or ())),
                read_only=bool(project.get("read_only", False)),
                tmpfs=tuple(str(t) for t in (project.get("tmpfs") or ())),
                labels=base_labels,
                healthcheck=project.get("healthcheck"),
                log_driver=project.get("log_driver"),
                log_options=project.get("log_options"),
                zero_downtime=bool(project.get("zero_downtime", False)),
                build=bool(project.get("build", False)),
                release=project.get("release"),
            )
            # If a raw v2 spec_hash override was precomputed, allow exact passthrough;
            # otherwise compute canonical v2-compatible hash.
            spec_hash = str(project.get("config_hash") or "") or compile_spec_hash(
                pre_spec, env_digest=env_digest
            )
            final_labels = {**base_labels, HASH_LABEL: spec_hash}
            containers.append(
                ContainerSpec(
                    name=pre_spec.name,
                    image=pre_spec.image,
                    type=pre_spec.type,
                    config_hash=spec_hash,
                    env=pre_spec.env,
                    volumes=pre_spec.volumes,
                    networks=pre_spec.networks,
                    network_mode=pre_spec.network_mode,
                    ports=pre_spec.ports,
                    command=pre_spec.command,
                    entrypoint=pre_spec.entrypoint,
                    user=pre_spec.user,
                    restart_policy=pre_spec.restart_policy,
                    mem_limit=pre_spec.mem_limit,
                    memswap_limit=pre_spec.memswap_limit,
                    nano_cpus=pre_spec.nano_cpus,
                    shm_size=pre_spec.shm_size,
                    dns=pre_spec.dns,
                    network_ips=pre_spec.network_ips,
                    cap_drop=pre_spec.cap_drop,
                    security_opt=pre_spec.security_opt,
                    cap_add=pre_spec.cap_add,
                    read_only=pre_spec.read_only,
                    tmpfs=pre_spec.tmpfs,
                    labels=final_labels,
                    healthcheck=pre_spec.healthcheck,
                    log_driver=pre_spec.log_driver,
                    log_options=pre_spec.log_options,
                    zero_downtime=pre_spec.zero_downtime,
                    build=pre_spec.build,
                    release=pre_spec.release,
                )
            )

        # Traefik route (including multi-box HA + multi-replica backends)
        domain = str(project.get("domain") or "").strip()
        access = _access_mode(svc_name, project.get("access"))
        if domain and access is not None:
            backends: list[BackendTarget] = []
            local_weight = int(project.get("local_weight", 1))
            peer_weight = int(project.get("peer_weight", 1))
            for cname in replica_names:
                backends.append(
                    BackendTarget(
                        url=_backend_url(cname, backend_port, backend_scheme),
                        box=box_name,
                        weight=local_weight,
                        health_path=health_path,
                    )
                )
            # Cross-box HA backends across Tailnet peers when service spans multiple boxes
            for peer_box in target_boxes:
                if peer_box == box_name:
                    continue
                peer_info = box_map.get(peer_box, {})
                peer_host = str(
                    peer_info.get("tailnet_ip")
                    or peer_info.get("tailnet_host")
                    or f"{peer_box}.tailnet.internal"
                )
                peer_port = int(project.get("peer_port") or backend_port)
                backends.append(
                    BackendTarget(
                        url=_backend_url(peer_host, peer_port, backend_scheme),
                        box=peer_box,
                        weight=peer_weight,
                        health_path=health_path,
                    )
                )

            raw_entrypoints = project.get("entrypoints")
            traefik_routes.append(
                TraefikRouteSpec(
                    domain=domain,
                    path_prefix=str(project.get("path_prefix") or "/"),
                    service_name=svc_name,
                    backends=tuple(backends),
                    access=access,
                    entrypoints=(
                        ("websecure",)
                        if raw_entrypoints is None
                        else tuple(str(ep) for ep in raw_entrypoints)
                    ),
                    middlewares=tuple(str(m) for m in (project.get("middlewares") or ())),
                    tls_certresolver=(
                        str(project["tls_certresolver"])
                        if "tls_certresolver" in project
                        and project["tls_certresolver"] is not None
                        else ("letsencrypt" if "tls_certresolver" not in project else None)
                    ),
                    passkey_auth=bool(project.get("passkey_auth", False)),
                    passkey_forward_url=str(project.get("passkey_forward_url") or ""),
                    vpn_allowlist=tuple(str(c) for c in (project.get("vpn_allowlist") or ())),
                    health_path=health_path,
                )
            )

        # Optional config files, egress, jobs, backups, log_archives, build_target
        for raw_cf in project.get("config_files") or ():
            if isinstance(raw_cf, Mapping):
                config_files.append(
                    ConfigFileSpec.from_dict({"service": svc_name, **raw_cf})
                )
        raw_egress = project.get("egress")
        if isinstance(raw_egress, Mapping):
            egress_rules.append(
                EgressRuleSpec.from_dict({"service": svc_name, **raw_egress})
            )
        for raw_job in project.get("jobs") or ():
            if isinstance(raw_job, Mapping):
                jobs.append(JobSpec.from_dict({"service": svc_name, **raw_job}))
        for raw_backup in project.get("backups") or ():
            if isinstance(raw_backup, Mapping):
                backups.append(
                    BackupTargetSpec.from_dict({"container": svc_name, **raw_backup})
                )
        raw_logs = project.get("log_archive")
        if isinstance(raw_logs, Mapping):
            log_archives.append(
                LogArchiveSpec.from_dict({"service": svc_name, **raw_logs})
            )
        raw_build = project.get("build_target")
        if isinstance(raw_build, Mapping):
            build_targets.append(
                BuildTargetSpec.from_dict({"service": svc_name, **raw_build})
            )

    manifest = HostManifest(
        manifest_id=manifest_id or f"mf-{uuid.uuid4().hex[:12]}",
        fleet_name=fleet_name,
        box_name=box_name,
        env=env,
        fleet_commit=fleet_commit,
        compiled_at=compiled_at or _now_rfc3339(),
        bay_version=bay_version,
        containers=tuple(containers),
        env_files=tuple(env_files),
        config_files=tuple(config_files),
        traefik_routes=tuple(traefik_routes),
        egress_rules=tuple(egress_rules),
        jobs=tuple(jobs),
        backups=tuple(backups),
        log_archives=tuple(log_archives),
        build_targets=tuple(build_targets),
        policy=policy or PolicySpec(),
    )

    if signing_private_key_b64:
        manifest = sign_manifest(manifest, signing_private_key_b64, key_id=signer_key_id)
    return manifest
