"""YAML catalog loader — scans catalog directories and returns service/accessory definitions."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any

from bay_cli.errors import BayError

# ruamel.yaml costs ~12 ms to import and this module is reached from
# `bay_cli.cli` (via commands/service.py), so the loader is built on first
# use instead of at import time. See tests/test_cli_import_time.py.
_yaml_singleton: Any = None


def _get_yaml() -> Any:
    """The shared ruamel YAML loader, built on first use."""
    global _yaml_singleton
    if _yaml_singleton is None:
        from ruamel.yaml import YAML

        _yaml_singleton = YAML()
        _yaml_singleton.preserve_quotes = True
    return _yaml_singleton


@dataclass
class CatalogEntry:
    """A service or accessory definition loaded from a YAML catalog file."""

    id: str
    name: str
    category: str  # "service" or "accessory"
    domain_prefix: str | None
    default_access: str  # "vpn" or "public"
    dependencies: list[str]
    spec_block: dict[str, Any]
    post_add_instructions: list[str]
    env_secret: list[str]
    config_files: list[str]
    definition_path: Path


_VALID_CATEGORIES = {"service", "accessory"}


def _package_framework_root() -> Path:
    """Resolve the framework root from this package's file location.

    The package lives at ``<framework_root>/src/bay_cli/``, so the
    framework root is three levels up from this file.
    """
    return Path(__file__).resolve().parent.parent.parent


def load_catalog(
    framework_root: Path,
    fleet_root: Path,
) -> dict[str, CatalogEntry]:
    """Load catalog entries from framework and consumer directories.

    Scans ``framework_root/catalog/`` then ``fleet_root/catalog/``.
    Consumer entries with the same ``meta.id`` override framework entries
    entirely (no merging).
    """
    catalog: dict[str, CatalogEntry] = {}

    fw_catalog_dir = framework_root / "catalog"
    if fw_catalog_dir.is_dir():
        catalog.update(_scan_catalog_dir(fw_catalog_dir))

    consumer_catalog_dir = fleet_root / "catalog"
    if consumer_catalog_dir.is_dir():
        catalog.update(_scan_catalog_dir(consumer_catalog_dir))

    return catalog


def _scan_catalog_dir(path: Path) -> dict[str, CatalogEntry]:
    """Scan a single catalog directory and return entries keyed by id.

    Supports two file forms:
    - Flat file: ``<id>.yml``
    - Directory form: ``<id>/definition.yml`` (takes precedence)
    """
    entries: dict[str, CatalogEntry] = {}
    seen_dirs: set[str] = set()

    # Pass 1: directory form (takes precedence)
    for child in sorted(path.iterdir()):
        if child.is_dir():
            defn_file = child / "definition.yml"
            if defn_file.is_file():
                entry = _load_definition(defn_file, child.name)
                entries[entry.id] = entry
                seen_dirs.add(child.name)

    # Pass 2: flat files (skip if directory form already loaded)
    for child in sorted(path.iterdir()):
        if child.is_file() and child.suffix == ".yml":
            stem = child.stem
            if stem in seen_dirs:
                continue  # directory form takes precedence
            entry = _load_definition(child, stem)
            entries[entry.id] = entry

    return entries


def _load_definition(source_path: Path, expected_id: str) -> CatalogEntry:
    """Parse a single YAML definition file and return a CatalogEntry."""
    with source_path.open() as f:
        data = _get_yaml().load(f)

    if not isinstance(data, dict):
        raise BayError(f"Catalog definition is not a YAML mapping: {source_path}")

    _validate_definition(data, source_path, expected_id)

    meta = data["meta"]
    defaults = data.get("defaults", {}) or {}
    spec = data["spec"]

    return CatalogEntry(
        id=meta["id"],
        name=meta["name"],
        category=meta["category"],
        domain_prefix=meta.get("domain_prefix"),
        default_access=defaults.get("access", "vpn"),
        dependencies=list(meta.get("dependencies") or []),
        spec_block=dict(spec),
        post_add_instructions=list(meta.get("post_add_instructions") or []),
        env_secret=_extract_env_secret(spec),
        config_files=list(spec.get("config_files") or []),
        definition_path=source_path,
    )


def _validate_definition(
    data: dict[str, Any],
    source_path: Path,
    expected_id: str,
) -> None:
    """Validate a catalog definition's required fields and structure."""
    # meta key
    meta = data.get("meta")
    if not isinstance(meta, dict):
        raise BayError(f"Missing or invalid 'meta' section in {source_path}")

    # Required meta fields
    for field_name in ("id", "name", "category"):
        val = meta.get(field_name)
        if not val or not isinstance(val, str):
            raise BayError(
                f"Missing or empty 'meta.{field_name}' in {source_path}"
            )

    # Category validation
    category = meta["category"]
    if category not in _VALID_CATEGORIES:
        raise BayError(
            f"Invalid meta.category '{category}' in {source_path} "
            f"(must be one of: {', '.join(sorted(_VALID_CATEGORIES))})"
        )

    # Filesystem name must match meta.id
    if meta["id"] != expected_id:
        raise BayError(
            f"Filesystem name '{expected_id}' does not match meta.id "
            f"'{meta['id']}' in {source_path}"
        )

    # Services must have domain_prefix
    if category == "service" and not meta.get("domain_prefix"):
        raise BayError(
            f"Service definition missing 'meta.domain_prefix' in {source_path}"
        )

    # spec key
    spec = data.get("spec")
    if not isinstance(spec, dict):
        raise BayError(f"Missing or invalid 'spec' section in {source_path}")


def _extract_env_secret(spec_block: dict[str, Any]) -> list[str]:
    """Extract secret key names from spec.env.secret.

    Handles both formats:
    - list[str]: ``["KEY1", "KEY2"]`` -> ``["KEY1", "KEY2"]``
    - dict[str, str]: ``{ENV_VAR: VAULT_KEY}`` -> ``["ENV_VAR"]``
    """
    env = spec_block.get("env")
    if not isinstance(env, dict):
        return []

    secret = env.get("secret")
    if secret is None:
        return []

    if isinstance(secret, list):
        return [str(s) for s in secret]
    if isinstance(secret, dict):
        return list(secret.keys())

    return []


_CONFIG_MOUNT_RE = re.compile(r"^\{\{\s*stack_dir\s*\}\}/config/(.+)$")
_ACCESS_MAP = {"vpn": "tailnet", "public": "public", "internal": "internal"}
_RESOURCE_KINDS = {"postgres", "redis"}


def _toml_str(value: Any) -> str:
    return json.dumps(str(value))


def _toml_str_list(values: list[Any]) -> str:
    return "[" + ", ".join(_toml_str(v) for v in values) + "]"


def _parse_accessory_port(raw_port: Any) -> tuple[int | None, str | None]:
    """Parse a catalog accessory ``port`` into ``(port_int, expose_mode)``."""
    if isinstance(raw_port, int) and not isinstance(raw_port, bool):
        return raw_port, None
    if not isinstance(raw_port, str):
        return None, None
    parts = raw_port.strip().split(":")
    if len(parts) == 3 and parts[1].isdigit():
        expose = "loopback" if parts[0] in ("127.0.0.1", "::1", "localhost") else None
        return int(parts[1]), expose
    if len(parts) == 2 and parts[0].isdigit():
        return int(parts[0]), None
    if len(parts) == 1 and parts[0].isdigit():
        return int(parts[0]), None
    return None, None


def render_toml_snippet(
    entry: CatalogEntry,
    *,
    fleet: str = "prod",
    box: str = "main",
    domain: str = "example.com",
    env: str = "production",
) -> str:
    """Render a catalog entry as a ready-to-paste Bay v2 TOML snippet.

    - ``category == "service"`` -> a valid ``bay.toml`` (for an app repo or
      ``projects/<id>/bay.toml`` in the fleet).
    - ``category == "accessory"`` -> a valid ``[resources.<id>]`` block for
      ``bay.fleet.toml``.
    """
    if entry.category == "accessory":
        return _render_accessory_toml(entry)
    return _render_service_toml(entry, fleet=fleet, box=box, domain=domain, env=env)


def _render_service_toml(
    entry: CatalogEntry,
    *,
    fleet: str,
    box: str,
    domain: str,
    env: str,
) -> str:
    spec = entry.spec_block
    lines: list[str] = [
        f"# {entry.name} — paste into bay.toml (or projects/{entry.id}/bay.toml in your fleet)",
        f"name = {_toml_str(entry.id)}",
        f"fleet = {_toml_str(fleet)}",
    ]

    if spec.get("image"):
        lines.append(f"image = {_toml_str(spec['image'])}")

    ports = spec.get("ports")
    if isinstance(ports, dict) and ports.get("internal") is not None:
        lines.append(f"port = {int(ports['internal'])}")

    if spec.get("healthcheck_path"):
        lines.append(f"health = {_toml_str(spec['healthcheck_path'])}")

    env_block = spec.get("env") if isinstance(spec.get("env"), dict) else {}
    secret_raw = env_block.get("secret")
    if isinstance(secret_raw, list) and secret_raw:
        lines.append(f"secrets = {_toml_str_list(secret_raw)}")

    needs: list[str] = []
    for dep in [*(entry.dependencies or []), *(spec.get("depends_on") or [])]:
        dep_s = str(dep)
        if dep_s and dep_s not in needs:
            needs.append(dep_s)
    if needs:
        lines.append(f"needs = {_toml_str_list(needs)}")

    access_mode = _ACCESS_MAP.get(entry.default_access, "public")
    lines.extend([
        "",
        "[access]",
        f"mode = {_toml_str(access_mode)}",
    ])

    clear_env = env_block.get("clear")
    if isinstance(clear_env, dict) and clear_env:
        lines.append("")
        lines.append("[env]")
        for key, val in clear_env.items():
            lines.append(f"{key} = {_toml_str(val)}")

    if isinstance(secret_raw, dict) and secret_raw:
        lines.append("")
        lines.append("[fleet_secrets]")
        for key, val in secret_raw.items():
            lines.append(f"{key} = {_toml_str(val)}")

    for vol in spec.get("volumes") or []:
        parts = str(vol).split(":")
        if len(parts) < 2:
            continue
        src, dest = parts[0], parts[1]
        cfg_match = _CONFIG_MOUNT_RE.match(src)
        if cfg_match:
            lines.extend([
                "",
                "[[mounts]]",
                f"from = {_toml_str('fleet:' + cfg_match.group(1))}",
                f"path = {_toml_str(dest)}",
            ])
        elif not src.startswith("/") and "{{" not in src:
            lines.extend([
                "",
                "[[mounts]]",
                f"volume = {_toml_str(src)}",
                f"path = {_toml_str(dest)}",
            ])

    subdomain = entry.domain_prefix or entry.id
    lines.extend([
        "",
        f"[deploy.{env}]",
        f"box = {_toml_str(box)}",
        f"domain = {_toml_str(f'{subdomain}.{domain}')}",
    ])

    if entry.post_add_instructions:
        lines.append("")
        for note in entry.post_add_instructions:
            lines.append(f"# Note: {note}")

    return "\n".join(lines) + "\n"


def _render_accessory_toml(entry: CatalogEntry) -> str:
    spec = entry.spec_block
    res_id = entry.id
    kind = res_id if res_id in _RESOURCE_KINDS else "container"
    lines: list[str] = [
        f"# {entry.name} — paste into bay.fleet.toml",
        f"[resources.{res_id}]",
        f"kind = {_toml_str(kind)}",
    ]

    if spec.get("image"):
        lines.append(f"image = {_toml_str(spec['image'])}")

    port_int, inferred_expose = _parse_accessory_port(spec.get("port"))
    expose = spec.get("expose") if spec.get("expose") in ("loopback", "tailnet") else inferred_expose
    if port_int is not None:
        lines.append(f"port = {port_int}")
        if expose:
            lines.append(f"expose = {_toml_str(expose)}")

    volumes = spec.get("volumes")
    if isinstance(volumes, list) and volumes:
        lines.append(f"volumes = {_toml_str_list(volumes)}")

    env_block = spec.get("env") if isinstance(spec.get("env"), dict) else {}
    clear_env = env_block.get("clear")
    if isinstance(clear_env, dict) and clear_env:
        lines.append("")
        lines.append(f"[resources.{res_id}.env]")
        for key, val in clear_env.items():
            lines.append(f"{key} = {_toml_str(val)}")

    secret_raw = env_block.get("secret")
    secret_map: dict[str, str] = {}
    if isinstance(secret_raw, dict):
        secret_map = {str(k): str(v) for k, v in secret_raw.items()}
    elif isinstance(secret_raw, list):
        secret_map = {str(k): str(k) for k in secret_raw}
    if secret_map:
        lines.append("")
        lines.append(f"[resources.{res_id}.secrets]")
        for key, val in secret_map.items():
            lines.append(f"{key} = {_toml_str(val)}")

    health = spec.get("healthcheck")
    if isinstance(health, dict) and isinstance(health.get("test"), list) and health["test"]:
        lines.append("")
        lines.append(f"[resources.{res_id}.health]")
        lines.append(f"test = {_toml_str_list(health['test'])}")
        for key in ("interval", "timeout", "start_period"):
            if health.get(key) is not None:
                lines.append(f"{key} = {_toml_str(health[key])}")
        if health.get("retries") is not None:
            lines.append(f"retries = {int(health['retries'])}")

    backup = spec.get("backup")
    if isinstance(backup, dict) and backup.get("method"):
        lines.append("")
        lines.append(f"[resources.{res_id}.backup]")
        lines.append(f"method = {_toml_str(backup['method'])}")
        for key in ("schedule", "source_path", "format"):
            if backup.get(key) is not None:
                lines.append(f"{key} = {_toml_str(backup[key])}")
        for key in ("retain", "max_age_hours"):
            if backup.get(key) is not None:
                lines.append(f"{key} = {int(backup[key])}")
        if isinstance(backup.get("databases"), list) and backup["databases"]:
            lines.append(f"databases = {_toml_str_list(backup['databases'])}")

    if entry.post_add_instructions:
        lines.append("")
        for note in entry.post_add_instructions:
            lines.append(f"# Note: {note}")

    return "\n".join(lines) + "\n"
