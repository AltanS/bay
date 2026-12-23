"""Bay v3 local developer twin (``bay dev``) and ephemeral PR previews (``bay preview``).

``render_dev_compose`` turns a project's ``bay.toml`` (plus optional fleet
resource versions from ``bay.fleet.toml``) into a local ``docker compose``
definition + ``.env`` twin so developers run the exact same Postgres, Redis,
env vars, and release commands locally as in production.

``build_preview_manifest`` and ``teardown_preview_manifest`` generate isolated,
TTL-labelled ephemeral PR preview :class:`bay_spec.models.HostManifest` objects
routed at ``pr-<n>.preview.<domain>`` with isolated database/schema names.
"""
from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from bay_cli.errors import BayError, ErrorCode
from bay_cli.v3_control import (
    load_fleet_doc,
    load_signing_private_key,
    load_v3_keys,
)
from bay_spec.compiler import compile_box_manifest
from bay_spec.models import HostManifest, render_env_file
from bay_spec.signing import sign_manifest

DEFAULT_POSTGRES_IMAGE = "postgres:16-alpine"
DEFAULT_REDIS_IMAGE = "redis:7-alpine"
DEFAULT_PREVIEW_TTL_HOURS = 72

#: A text that YAML reads as text without quotes. It starts with a letter or a
#: slash: `1.10`, `1e3`, `1:30` and `.5` would become numbers.
_SAFE_YAML_SCALAR_RE = re.compile(r"^[A-Za-z/][A-Za-z0-9._/@:+-]*$")
_YAML_RESERVED = frozenset(
    {"true", "false", "null", "yes", "no", "on", "off", "~", "y", "n"}
)


def _yaml_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return str(value)
    text = str(value)
    if (
        text
        and text.lower() not in _YAML_RESERVED
        and _SAFE_YAML_SCALAR_RE.match(text)
        and not text.endswith(":")
    ):
        return text
    escaped = (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\t", "\\t")
        .replace("$", "$$")  # docker compose replaces $NAME, and $$ is a plain $
    )
    return f'"{escaped}"'


def _dump_yaml_lines(obj: Any, indent: int = 0) -> list[str]:
    """Deterministic stdlib YAML renderer for docker-compose structures."""
    pad = " " * indent
    if isinstance(obj, Mapping):
        if not obj:
            return [f"{pad}{{}}"]
        lines: list[str] = []
        for key, val in obj.items():
            k_str = _yaml_scalar(str(key))
            if isinstance(val, Mapping):
                if not val:
                    lines.append(f"{pad}{k_str}: {{}}")
                else:
                    lines.append(f"{pad}{k_str}:")
                    lines.extend(_dump_yaml_lines(val, indent + 2))
            elif isinstance(val, list | tuple):
                if not val:
                    lines.append(f"{pad}{k_str}: []")
                else:
                    lines.append(f"{pad}{k_str}:")
                    lines.extend(_dump_yaml_lines(val, indent + 2))
            else:
                lines.append(f"{pad}{k_str}: {_yaml_scalar(val)}")
        return lines
    if isinstance(obj, list | tuple):
        lines = []
        for item in obj:
            if isinstance(item, Mapping) and item:
                sub = _dump_yaml_lines(item, indent + 2)
                first = sub[0].lstrip()
                lines.append(f"{pad}- {first}")
                lines.extend(sub[1:])
            elif isinstance(item, list | tuple) and item:
                lines.append(f"{pad}-")
                lines.extend(_dump_yaml_lines(item, indent + 2))
            else:
                lines.append(f"{pad}- {_yaml_scalar(item)}")
        return lines
    return [f"{pad}{_yaml_scalar(obj)}"]


def dump_compose_yaml(compose: Mapping[str, Any]) -> str:
    """Render a compose dictionary into clean, deterministic YAML."""
    return "\n".join(_dump_yaml_lines(compose)) + "\n"


def _resolve_bay_toml(path: Path | str) -> Path:
    p = Path(path)
    if p.is_dir():
        candidate = p / "bay.toml"
        if candidate.is_file():
            return candidate
        raise BayError(
            f"bay.toml not found in directory {p}",
            code=ErrorCode.NOT_FOUND,
        )
    if not p.is_file():
        raise BayError(f"bay.toml not found at {p}", code=ErrorCode.NOT_FOUND)
    return p


def _parse_needs(raw_needs: Any) -> dict[str, dict[str, Any]]:
    if raw_needs is None:
        return {}
    if isinstance(raw_needs, list | tuple):
        return {str(name): {} for name in raw_needs if str(name).strip()}
    if isinstance(raw_needs, Mapping):
        out: dict[str, dict[str, Any]] = {}
        for k, v in raw_needs.items():
            out[str(k)] = dict(v) if isinstance(v, Mapping) else {}
        return out
    return {}


def _load_fleet_resources(fleet_dir: Path | str | None) -> dict[str, dict[str, Any]]:
    if fleet_dir is None:
        return {}
    root = Path(fleet_dir)
    if not (root / "bay.fleet.toml").is_file():
        return {}
    fleet_doc = load_fleet_doc(root)
    raw_res = fleet_doc.get("resources")
    if not isinstance(raw_res, Mapping):
        return {}
    return {str(k): dict(v) for k, v in raw_res.items() if isinstance(v, Mapping)}


def _sanitize_ident(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_]+", "_", name.lower()).strip("_")
    return cleaned or "app"


def _format_release_command(raw_release: Any) -> str | list[str] | None:
    if raw_release is None:
        return None
    if isinstance(raw_release, str):
        return raw_release
    if isinstance(raw_release, list | tuple):
        return [str(x) for x in raw_release]
    return str(raw_release)


def render_dev_compose(
    bay_toml_path: Path | str,
    fleet_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Read ``bay.toml`` and generate a local ``docker compose`` + env twin."""
    toml_path = _resolve_bay_toml(bay_toml_path)
    try:
        doc = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise BayError(f"failed to parse {toml_path}: {exc}", code=ErrorCode.CONFIG_ERROR) from exc
    if not isinstance(doc, Mapping) or not doc.get("name"):
        raise BayError(f"{toml_path} missing required 'name' field", code=ErrorCode.CONFIG_ERROR)

    project = str(doc["name"])
    safe_db = _sanitize_ident(project)
    fleet_resources = _load_fleet_resources(fleet_dir)

    # Collect needs across main service and sibling services
    main_needs = _parse_needs(doc.get("needs"))
    all_needs: dict[str, dict[str, Any]] = dict(main_needs)
    raw_services = doc.get("services")
    if isinstance(raw_services, Mapping):
        for svc_cfg in raw_services.values():
            if isinstance(svc_cfg, Mapping):
                for k, v in _parse_needs(svc_cfg.get("needs")).items():
                    all_needs.setdefault(k, v)

    compose_services: dict[str, dict[str, Any]] = {}
    compose_volumes: dict[str, dict[str, Any]] = {}
    need_env_defaults: dict[str, str] = {}
    need_depends: dict[str, dict[str, str]] = {}

    # Backing services from `needs`
    for need_name, need_cfg in sorted(all_needs.items()):
        res_cfg = fleet_resources.get(need_name, {})
        kind = str(res_cfg.get("kind") or need_name)
        if need_name == "postgres" or kind == "postgres":
            pg_image = str(res_cfg.get("image") or DEFAULT_POSTGRES_IMAGE)
            pg_vol = f"{safe_db}_pgdata"
            compose_volumes[pg_vol] = {}
            compose_services[need_name] = {
                "image": pg_image,
                "environment": {
                    "POSTGRES_DB": safe_db,
                    "POSTGRES_USER": safe_db,
                    "POSTGRES_PASSWORD": "bay-dev-password",
                },
                "ports": ["127.0.0.1:5432:5432"],
                "volumes": [f"{pg_vol}:/var/lib/postgresql/data"],
                "healthcheck": {
                    "test": ["CMD-SHELL", f"pg_isready -U {safe_db} -d {safe_db}"],
                    "interval": "5s",
                    "timeout": "3s",
                    "retries": 10,
                },
            }
            env_var = str(need_cfg.get("env") or "DATABASE_URL")
            need_env_defaults[env_var] = (
                f"postgresql://{safe_db}:bay-dev-password@{need_name}:5432/{safe_db}"
            )
            need_depends[need_name] = {"condition": "service_healthy"}
        elif need_name == "redis" or kind == "redis":
            redis_image = str(res_cfg.get("image") or DEFAULT_REDIS_IMAGE)
            compose_services[need_name] = {
                "image": redis_image,
                "ports": ["127.0.0.1:6379:6379"],
                "healthcheck": {
                    "test": ["CMD", "redis-cli", "ping"],
                    "interval": "5s",
                    "timeout": "3s",
                    "retries": 10,
                },
            }
            env_var = str(need_cfg.get("env") or "REDIS_URL")
            need_env_defaults[env_var] = f"redis://{need_name}:6379/0"
            need_depends[need_name] = {"condition": "service_healthy"}
        elif res_cfg.get("image"):
            svc_def: dict[str, Any] = {"image": str(res_cfg["image"])}
            if res_cfg.get("port"):
                p = int(res_cfg["port"])
                svc_def["ports"] = [f"127.0.0.1:{p}:{p}"]
            if isinstance(res_cfg.get("env"), Mapping):
                svc_def["environment"] = {str(k): str(v) for k, v in res_cfg["env"].items()}
            compose_services[need_name] = svc_def
            need_depends[need_name] = {"condition": "service_started"}

    # Build local env map for the main app
    local_env: dict[str, str] = {"BAY_DEV": "1"}
    if isinstance(doc.get("env"), Mapping):
        local_env.update({str(k): str(v) for k, v in doc["env"].items()})
    for env_k, env_v in need_env_defaults.items():
        local_env.setdefault(env_k, env_v)
    for secret_key in doc.get("secrets") or ():
        local_env.setdefault(str(secret_key), f"dev-{str(secret_key).lower()}")
    if isinstance(doc.get("fleet_secrets"), Mapping):
        for env_key in doc["fleet_secrets"]:
            local_env.setdefault(str(env_key), f"dev-{str(env_key).lower()}")

    # Main app service
    main_svc: dict[str, Any] = {}
    raw_build = doc.get("build")
    if isinstance(raw_build, Mapping):
        build_block: dict[str, Any] = {
            "context": str(raw_build.get("context") or "."),
            "dockerfile": str(raw_build.get("dockerfile") or "Dockerfile"),
        }
        if isinstance(raw_build.get("args"), Mapping) and raw_build["args"]:
            build_block["args"] = {str(k): str(v) for k, v in raw_build["args"].items()}
        main_svc["build"] = build_block
    elif doc.get("image"):
        main_svc["image"] = str(doc["image"])
    else:
        main_svc["build"] = {"context": ".", "dockerfile": "Dockerfile"}

    if doc.get("command"):
        main_svc["command"] = doc["command"]

    port = doc.get("port")
    if isinstance(port, int):
        main_svc["ports"] = [f"127.0.0.1:{port}:{port}"]

    main_svc["environment"] = dict(sorted(local_env.items()))

    # Mounts
    app_mounts: list[str] = []
    for mount in doc.get("mounts") or ():
        if not isinstance(mount, Mapping) or not mount.get("path"):
            continue
        target_path = str(mount["path"])
        if mount.get("volume"):
            vol_name = f"{safe_db}_{_sanitize_ident(str(mount['volume']))}"
            compose_volumes[vol_name] = {}
            app_mounts.append(f"{vol_name}:{target_path}")
        elif mount.get("from"):
            src_from = str(mount["from"])
            if src_from.startswith("fleet:"):
                rel = src_from[len("fleet:") :]
                host_src = str(Path(fleet_dir) / "files" / rel) if fleet_dir else f"./files/{rel}"
            else:
                host_src = f"./{src_from}"
            app_mounts.append(f"{host_src}:{target_path}:ro")
    if app_mounts:
        main_svc["volumes"] = app_mounts

    # Healthcheck
    raw_health = doc.get("health")
    if isinstance(raw_health, str) and raw_health.startswith("/") and isinstance(port, int):
        hc_cmd = f"curl -fsS http://127.0.0.1:{port}{raw_health} >/dev/null || exit 1"
        main_svc["healthcheck"] = {
            "test": ["CMD-SHELL", hc_cmd],
            "interval": "10s",
            "timeout": "3s",
            "retries": 5,
        }

    main_deps = {k: need_depends[k] for k in sorted(main_needs) if k in need_depends}
    if main_deps:
        main_svc["depends_on"] = main_deps

    compose_services[project] = main_svc

    # Optional release one-shot service
    release_cmd = _format_release_command(doc.get("release"))
    if release_cmd is not None:
        release_svc: dict[str, Any] = {
            "profiles": ["release"],
            "environment": dict(sorted(local_env.items())),
            "command": release_cmd,
        }
        if "build" in main_svc:
            release_svc["build"] = main_svc["build"]
        elif "image" in main_svc:
            release_svc["image"] = main_svc["image"]
        if main_deps:
            release_svc["depends_on"] = main_deps
        compose_services["release"] = release_svc

    # Sibling [services.<svc>]
    if isinstance(raw_services, Mapping):
        for svc_key, raw_svc in sorted(raw_services.items()):
            if not isinstance(raw_svc, Mapping):
                continue
            sib: dict[str, Any] = {}
            if isinstance(raw_svc.get("build"), Mapping):
                sib["build"] = {
                    "context": str(raw_svc["build"].get("context") or "."),
                    "dockerfile": str(raw_svc["build"].get("dockerfile") or "Dockerfile"),
                }
            elif raw_svc.get("image"):
                sib["image"] = str(raw_svc["image"])
            elif "build" in main_svc:
                sib["build"] = main_svc["build"]
            elif "image" in main_svc:
                sib["image"] = main_svc["image"]

            if raw_svc.get("command"):
                sib["command"] = raw_svc["command"]
            if isinstance(raw_svc.get("port"), int):
                sp = int(raw_svc["port"])
                sib["ports"] = [f"127.0.0.1:{sp}:{sp}"]

            sib_env = dict(local_env) if raw_svc.get("inherit") else {"BAY_DEV": "1"}
            sib_needs = _parse_needs(raw_svc.get("needs"))
            for nk in sib_needs:
                if nk == "postgres":
                    ek = str(sib_needs[nk].get("env") or "DATABASE_URL")
                    if ek in need_env_defaults:
                        sib_env.setdefault(ek, need_env_defaults[ek])
                elif nk == "redis":
                    ek = str(sib_needs[nk].get("env") or "REDIS_URL")
                    if ek in need_env_defaults:
                        sib_env.setdefault(ek, need_env_defaults[ek])
            if isinstance(raw_svc.get("env"), Mapping):
                sib_env.update({str(k): str(v) for k, v in raw_svc["env"].items()})
            sib["environment"] = dict(sorted(sib_env.items()))
            sib_deps = {k: need_depends[k] for k in sorted(sib_needs) if k in need_depends}
            if sib_deps:
                sib["depends_on"] = sib_deps
            compose_services[f"{project}-{svc_key}"] = sib

    compose_doc: dict[str, Any] = {"services": compose_services}
    if compose_volumes:
        compose_doc["volumes"] = compose_volumes

    compose_yaml = dump_compose_yaml(compose_doc)
    env_file_content = render_env_file(local_env)
    return {
        "ok": True,
        "project": project,
        "bay_toml": str(toml_path),
        "compose": compose_doc,
        "compose_yaml": compose_yaml,
        "env": dict(sorted(local_env.items())),
        "env_file_content": env_file_content,
        "release_command": release_cmd,
        "services": sorted(compose_services.keys()),
        "needs": sorted(all_needs.keys()),
    }


def write_dev_compose(
    bay_toml_path: Path | str,
    *,
    output_dir: Path | str | None = None,
    fleet_dir: Path | str | None = None,
    compose_filename: str = "compose.bay-dev.yml",
    env_filename: str = ".env.bay-dev",
) -> dict[str, Any]:
    """Render and write local dev compose + env files to ``output_dir``."""
    rendered = render_dev_compose(bay_toml_path, fleet_dir=fleet_dir)
    target_dir = Path(output_dir) if output_dir is not None else Path(rendered["bay_toml"]).parent
    target_dir.mkdir(parents=True, exist_ok=True)
    compose_path = target_dir / compose_filename
    env_path = target_dir / env_filename
    compose_path.write_text(rendered["compose_yaml"], encoding="utf-8")
    env_path.write_text(rendered["env_file_content"], encoding="utf-8")
    return {
        **rendered,
        "compose_path": str(compose_path),
        "env_path": str(env_path),
    }


# ── Ephemeral PR previews ───────────────────────────────────────────────────


def preview_container_name(project: str, pr_number: int) -> str:
    """Return the isolated container name for a PR preview."""
    return f"{project}-pr-{pr_number}"


_DOMAIN_RE = re.compile(
    r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$", re.IGNORECASE
)


def preview_domain(pr_number: int, base_domain: str) -> str:
    """Return ``pr-<n>.preview.<base_domain>``. Raise when it is not a domain name.

    The domain goes into a Traefik rule, where a backtick would end the host name.
    """
    cleaned_domain = base_domain.strip().lstrip(".")
    if not _DOMAIN_RE.fullmatch(cleaned_domain):
        raise BayError(
            f"{base_domain!r} is not a domain name", code=ErrorCode.VALIDATION_ERROR
        )
    return f"pr-{pr_number}.preview.{cleaned_domain}"


def preview_db_name(project: str, pr_number: int) -> str:
    """Return a Postgres-safe isolated database name (<= 63 chars)."""
    suffix = f"_pr_{pr_number}"
    prefix = _sanitize_ident(project)[: max(1, 63 - len(suffix))]
    return f"{prefix}{suffix}"


def is_preview_box(box_cfg: Mapping[str, Any]) -> bool:
    """True for a box of the ``preview`` environment, the only one that takes a live preview."""
    return str(box_cfg.get("env") or "") == "preview"


def _resolve_preview_context(
    fleet_dir: Path | str,
    project: str,
    *,
    box_name: str | None = None,
) -> tuple[str, str, dict[str, dict[str, Any]], dict[str, Any]]:
    root = Path(fleet_dir)
    fleet_name = root.name or "bay"
    resolved_box = box_name or ""
    boxes: dict[str, dict[str, Any]] = {}

    if (root / "bay.fleet.toml").is_file():
        fdoc = load_fleet_doc(root)
        fleet_name = str(fdoc.get("name") or fleet_name)
        raw_boxes = fdoc.get("boxes")
        if isinstance(raw_boxes, Mapping):
            boxes = {str(k): dict(v) for k, v in raw_boxes.items() if isinstance(v, Mapping)}
        if not resolved_box:
            # Never fall back to default_box: it is a production box.
            resolved_box = next(
                (name for name, cfg in sorted(boxes.items()) if is_preview_box(cfg)), ""
            )
            if not resolved_box:
                raise BayError(
                    'no box in bay.fleet.toml has env = "preview"',
                    code=ErrorCode.NOT_FOUND,
                    hint="Name the box with --box <name>.",
                )
    elif not resolved_box:
        resolved_box = "preview-box"

    proj_doc: dict[str, Any] = {}
    proj_toml = root / "projects" / project / "bay.toml"
    if proj_toml.is_file():
        parsed = tomllib.loads(proj_toml.read_text(encoding="utf-8"))
        if isinstance(parsed, Mapping):
            proj_doc = dict(parsed)

    return fleet_name, resolved_box, boxes, proj_doc


def build_preview_manifest(
    fleet_dir: Path | str,
    project: str,
    pr_number: int,
    image: str,
    base_domain: str,
    *,
    box_name: str | None = None,
    env: str = "preview",
    ttl_hours: int = DEFAULT_PREVIEW_TTL_HOURS,
    port: int | None = None,
    extra_env: Mapping[str, str] | None = None,
    secrets: Mapping[str, str] | None = None,
    signing_private_key_b64: str | None = None,
    box_public_key_b64: str | None = None,
    now: datetime | None = None,
) -> HostManifest:
    """Generate an isolated ephemeral PR preview :class:`HostManifest`.

    Routes traffic to ``pr-<n>.preview.<base_domain>``, assigns an isolated
    DB/schema name (``<project>_pr_<n>`` / ``pr_<n>``), and embeds auto-teardown
    TTL labels and a teardown job schedule on the manifest.
    """
    if not project.strip():
        raise BayError("project name must be non-empty", code=ErrorCode.VALIDATION_ERROR)
    if pr_number <= 0:
        raise BayError("pr_number must be a positive integer", code=ErrorCode.VALIDATION_ERROR)
    if not image.strip():
        raise BayError("image must be non-empty", code=ErrorCode.VALIDATION_ERROR)
    if not base_domain.strip():
        raise BayError("base_domain must be non-empty", code=ErrorCode.VALIDATION_ERROR)
    if ttl_hours <= 0:
        raise BayError("ttl_hours must be positive", code=ErrorCode.VALIDATION_ERROR)

    root = Path(fleet_dir)
    fleet_name, target_box, boxes, proj_doc = _resolve_preview_context(
        root, project, box_name=box_name
    )

    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    expires_at = (current + timedelta(hours=ttl_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")

    cname = preview_container_name(project, pr_number)
    domain = preview_domain(pr_number, base_domain)
    db_name = preview_db_name(project, pr_number)
    schema_name = f"pr_{pr_number}"

    eff_port = int(port or proj_doc.get("port") or 8080)
    raw_health = proj_doc.get("health")
    health_path = (
        str(raw_health)
        if isinstance(raw_health, str) and raw_health.startswith("/")
        else ""
    )

    merged_env: dict[str, str] = {}
    if isinstance(proj_doc.get("env"), Mapping):
        merged_env.update({str(k): str(v) for k, v in proj_doc["env"].items()})
    merged_env.update(
        {
            "BAY_PREVIEW": "true",
            "BAY_PREVIEW_PROJECT": project,
            "BAY_PREVIEW_PR": str(pr_number),
            "BAY_PREVIEW_DOMAIN": domain,
            "BAY_PREVIEW_DB": db_name,
            "BAY_PREVIEW_SCHEMA": schema_name,
            "BAY_PREVIEW_EXPIRES_AT": expires_at,
        }
    )
    needs = _parse_needs(proj_doc.get("needs"))
    if "postgres" in needs:
        db_env_key = str(needs["postgres"].get("env") or "DATABASE_URL")
        merged_env.setdefault(
            db_env_key,
            f"postgresql://postgres@postgres:5432/{db_name}?options=-csearch_path%3D{schema_name}",
        )
    if extra_env:
        merged_env.update({str(k): str(v) for k, v in extra_env.items()})

    labels = {
        "bay.preview": "true",
        "bay.preview.project": project,
        "bay.preview.pr": str(pr_number),
        "bay.preview.ttl_hours": str(ttl_hours),
        "bay.preview.expires_at": expires_at,
        "bay.preview.db": db_name,
        "bay.preview.schema": schema_name,
        "bay.preview.domain": domain,
    }

    pub_keys = load_v3_keys(root)
    eff_sign_key = (
        signing_private_key_b64
        if signing_private_key_b64 is not None
        else load_signing_private_key(root)
    )
    eff_key_id = str(pub_keys.get("signing_key_id") or "")
    eff_box_pub = box_public_key_b64
    if eff_box_pub is None:
        raw_box_pubs = pub_keys.get("boxes")
        if isinstance(raw_box_pubs, Mapping):
            entry = raw_box_pubs.get(target_box)
            if isinstance(entry, Mapping) and entry.get("public_key_b64"):
                eff_box_pub = str(entry["public_key_b64"])

    secrets_map: dict[str, dict[str, str]] = {}
    if secrets:
        secrets_map[cname] = {str(k): str(v) for k, v in secrets.items()}

    preview_project: dict[str, Any] = {
        "name": cname,
        "image": image,
        "type": "service",
        "boxes": [target_box],
        "port": eff_port,
        "domain": domain,
        "access": "public",
        "health_path": health_path,
        "env": merged_env,
        "env_path": f"{cname}.env",
        "labels": labels,
        "mem_limit": proj_doc.get("memory"),
        "cpus": proj_doc.get("cpus"),
        "release": proj_doc.get("release"),
        "zero_downtime": False,
        "jobs": [
            {
                "name": f"teardown-{cname}",
                "schedule": "0 * * * *",
                "command": (
                    f"bay preview down {pr_number} --project {project} "
                    f"--if-expired-before {expires_at}"
                ),
                "container": cname,
                "enabled": True,
            }
        ],
    }

    return compile_box_manifest(
        fleet_name=fleet_name,
        box_name=target_box,
        env=env,
        projects=[preview_project],
        boxes=boxes,
        secrets=secrets_map,
        manifest_id=f"preview-{project}-pr-{pr_number}",
        compiled_at=current.strftime("%Y-%m-%dT%H:%M:%SZ"),
        box_public_key_b64=eff_box_pub,
        signing_private_key_b64=eff_sign_key,
        signer_key_id=eff_key_id,
    )


def teardown_preview_manifest(
    fleet_dir: Path | str,
    project: str,
    pr_number: int,
    *,
    box_name: str | None = None,
    env: str = "preview",
    existing_manifest: HostManifest | None = None,
    signing_private_key_b64: str | None = None,
    now: datetime | None = None,
) -> HostManifest:
    """Build a teardown :class:`HostManifest` with the PR preview container & route removed."""
    if not project.strip():
        raise BayError("project name must be non-empty", code=ErrorCode.VALIDATION_ERROR)
    if pr_number <= 0:
        raise BayError("pr_number must be a positive integer", code=ErrorCode.VALIDATION_ERROR)

    root = Path(fleet_dir)
    fleet_name, target_box, _boxes, _proj_doc = _resolve_preview_context(
        root, project, box_name=box_name
    )
    cname = preview_container_name(project, pr_number)
    pr_str = str(pr_number)
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)

    pub_keys = load_v3_keys(root)
    eff_sign_key = (
        signing_private_key_b64
        if signing_private_key_b64 is not None
        else load_signing_private_key(root)
    )
    eff_key_id = str(pub_keys.get("signing_key_id") or "")

    if existing_manifest is not None:
        kept_containers = tuple(
            c
            for c in existing_manifest.containers
            if c.name != cname
            and not (
                c.labels.get("bay.preview") == "true"
                and c.labels.get("bay.preview.project") == project
                and c.labels.get("bay.preview.pr") == pr_str
            )
        )
        kept_envs = tuple(e for e in existing_manifest.env_files if e.service != cname)
        kept_routes = tuple(
            r for r in existing_manifest.traefik_routes if r.service_name != cname
        )
        kept_jobs = tuple(
            j
            for j in existing_manifest.jobs
            if j.service != cname and j.container != cname and j.name != f"teardown-{cname}"
        )
        manifest = replace(
            existing_manifest,
            manifest_id=f"preview-teardown-{project}-pr-{pr_number}",
            compiled_at=current.strftime("%Y-%m-%dT%H:%M:%SZ"),
            containers=kept_containers,
            env_files=kept_envs,
            traefik_routes=kept_routes,
            jobs=kept_jobs,
            signature=None,
        )
    else:
        manifest = HostManifest(
            manifest_id=f"preview-teardown-{project}-pr-{pr_number}",
            fleet_name=fleet_name,
            box_name=target_box,
            env=env,
            compiled_at=current.strftime("%Y-%m-%dT%H:%M:%SZ"),
            containers=(),
            env_files=(),
            traefik_routes=(),
            jobs=(),
        )

    if eff_sign_key:
        manifest = sign_manifest(manifest, eff_sign_key, key_id=eff_key_id)
    return manifest


def preview_targets_for_teardown(
    project: str,
    pr_number: int,
    base_domain: str = "",
) -> dict[str, Any]:
    """Return structured teardown metadata (container, DB, schema, domain) for a PR preview."""
    out: dict[str, Any] = {
        "project": project,
        "pr_number": pr_number,
        "container": preview_container_name(project, pr_number),
        "database": preview_db_name(project, pr_number),
        "schema": f"pr_{pr_number}",
    }
    if base_domain:
        out["domain"] = preview_domain(pr_number, base_domain)
    return out
