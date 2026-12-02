"""Desired-state bundle: the CLI -> server contract.

The CLI renders every container's fully-resolved spec — env (incl. vault
secrets) already merged, config_hash precomputed where vault is decrypted — into
a JSON bundle and ships it over the existing SSH connection. This module loads
it back into typed ContainerSpecs on the server. Secrets live only in the
in-flight bundle (deleted after the run) and the container env; never a new
persistent store, and never in the config_hash label (that's an opaque hash).
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .models import ContainerSpec, ReconcilerConfig, healthcheck_to_sdk
from .observe import MANAGED_LABEL

_VALID_TYPES = ("service", "accessory", "infra")


def _healthcheck(d: Mapping[str, Any]) -> Mapping[str, object] | None:
    """This entry's healthcheck with its durations already in nanoseconds.

    Load time is deliberate. A duration the docker SDK cannot accept has to
    stop the run HERE, before the fleet is observed and before any action is
    planned, because a Recreate removes the running container before it creates
    the replacement. Validating at create time is validating after the outage
    has started. The message names the service, the key and the value, so the
    operator reads a fixable sentence instead of a Go unmarshal error.

    The spec's config_hash is NOT recomputed from this. It arrives precomputed
    in the bundle from `bay_spec_hash` over the raw inventory spec, so
    converting here cannot recreate a container that was a NoOp before.
    """
    raw = d.get("healthcheck")
    if not raw:
        return raw
    try:
        return healthcheck_to_sdk(raw)
    except ValueError as exc:
        raise ValueError(f"{d.get('name')!r}: {exc}") from exc


def spec_from_dict(d: Mapping[str, Any]) -> ContainerSpec:
    """Build a ContainerSpec from one bundle entry (raising on a bad type)."""
    ctype = d["type"]
    if ctype not in _VALID_TYPES:
        raise ValueError(f"invalid container type {ctype!r} for {d.get('name')!r}")
    return ContainerSpec(
        name=d["name"],
        image=d["image"],
        type=ctype,
        config_hash=d["config_hash"],
        env=dict(d.get("env") or {}),
        volumes=tuple(d.get("volumes") or ()),
        networks=tuple(d.get("networks") or ()),
        network_mode=d.get("network_mode"),
        ports=tuple(d.get("ports") or ()),
        command=d.get("command"),
        entrypoint=d.get("entrypoint"),
        user=d.get("user"),
        restart_policy=d.get("restart_policy") or "unless-stopped",
        mem_limit=d.get("mem_limit"),
        memswap_limit=d.get("memswap_limit"),
        nano_cpus=_nano_cpus(d),
        shm_size=_shm_size(d),
        dns=_dns(d),
        network_ips=_network_ips(d),
        cap_drop=_str_tuple(d, "cap_drop"),
        security_opt=_str_tuple(d, "security_opt"),
        cap_add=_str_tuple(d, "cap_add"),
        read_only=_read_only(d),
        tmpfs=_tmpfs(d),
        labels=dict(d.get("labels") or {}),
        healthcheck=_healthcheck(d),
        log_driver=d.get("log_driver"),
        log_options=d.get("log_options"),
        zero_downtime=bool(d.get("zero_downtime", False)),
        build=bool(d.get("build", False)),
        release=_release(d),
        env_file_change=_env_file_change(d),
    )


def _nano_cpus(d: Mapping[str, Any]) -> int | None:
    """The spec's ``cpus`` as docker NanoCpus (``round(cpus * 1e9)``), or None when unset.

    Only a real number from 0.01 is accepted (a bool is not one; docker's own
    minimum is 0.01), so a wrong shape fails at load time and never reaches
    docker as "no limit".
    """
    raw = d.get("cpus")
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int | float) or raw < 0.01:
        raise ValueError(f"{d.get('name')!r}: cpus must be a number from 0.01")
    return round(raw * 1e9)


_SHM_SIZE = re.compile(r"^([1-9][0-9]*)([bkmg]?)$", re.IGNORECASE)
_SHM_UNITS = {"": 1, "b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}


def _shm_size(d: Mapping[str, Any]) -> int | None:
    """The spec's ``shm_size`` (``256m``) as bytes for docker ``ShmSize``, or None when unset.

    Same size syntax as ``memory`` (a count with an optional unit b, k, m or g,
    powers of 1024). A wrong shape fails at load time and never reaches docker
    as "default size".
    """
    raw = d.get("shm_size")
    if raw is None:
        return None
    match = _SHM_SIZE.match(raw.strip()) if isinstance(raw, str) else None
    if match is None:
        raise ValueError(f"{d.get('name')!r}: shm_size must be a size such as 256m or 1g")
    return int(match.group(1)) * _SHM_UNITS[match.group(2).lower()]


def _dns(d: Mapping[str, Any]) -> tuple[str, ...]:
    """The spec's ``dns`` resolver list, or ``()``. A bad shape fails at load time."""
    raw = d.get("dns")
    if raw is None:
        return ()
    if isinstance(raw, list | tuple) and all(isinstance(a, str) and a for a in raw):
        return tuple(raw)
    raise ValueError(f"{d.get('name')!r}: dns must be a list of address strings")


def _str_tuple(d: Mapping[str, Any], key: str) -> tuple[str, ...]:
    """A list of non-empty strings under ``key``, or ``()``. A bad shape fails at load time."""
    raw = d.get(key)
    if raw is None:
        return ()
    if isinstance(raw, list | tuple) and all(isinstance(a, str) and a for a in raw):
        return tuple(raw)
    raise ValueError(f"{d.get('name')!r}: {key} must be a list of strings")


def _read_only(d: Mapping[str, Any]) -> bool:
    """The spec's ``read_only`` flag. Only a real bool (or absent/None) is accepted.

    A string such as ``"false"`` would be truthy, so a wrong shape fails at
    load time instead of locking a root filesystem the operator meant to leave
    writable.
    """
    raw = d.get("read_only")
    if raw is None:
        return False
    if isinstance(raw, bool):
        return raw
    raise ValueError(f"{d.get('name')!r}: read_only must be true or false")


def _tmpfs(d: Mapping[str, Any]) -> tuple[str, ...]:
    """``"<absolute path>[:<options>]"`` entries, or ``()``. A bad shape fails at load time."""
    entries = _str_tuple(d, "tmpfs")
    for entry in entries:
        if not entry.startswith("/"):
            raise ValueError(
                f"{d.get('name')!r}: tmpfs entries must be absolute paths, got {entry!r}"
            )
    return entries


def _network_ips(d: Mapping[str, Any]) -> dict[str, str]:
    """``{network: IPv4 address}`` for fixed addresses, or ``{}``.

    Every key must be one of the entry's ``networks``: an address for a network
    the container never joins would be silently ignored by the create.
    """
    raw = d.get("network_ips")
    if not raw:
        return {}
    networks = set(d.get("networks") or ())
    if not isinstance(raw, Mapping) or not all(
        isinstance(k, str) and isinstance(v, str) and v and k in networks for k, v in raw.items()
    ):
        raise ValueError(
            f"{d.get('name')!r}: network_ips must map networks of the entry to addresses"
        )
    return dict(raw)


def _release(d: Mapping[str, Any]) -> str | tuple[str, ...] | None:
    """The spec's ``release`` command, or None. Checked at load time, before anything runs.

    A string is a shell command. A non-empty list of strings is an argument
    vector for the image ENTRYPOINT.
    """
    raw = d.get("release")
    if raw is None:
        return None
    if isinstance(raw, str) and raw.strip():
        return raw
    if isinstance(raw, list) and raw and all(isinstance(a, str) for a in raw) and raw[0].strip():
        return tuple(raw)
    raise ValueError(
        f"{d.get('name')!r}: release must be a non-empty string or a non-empty list of strings"
    )


def _env_file_change(d: Mapping[str, Any]) -> Mapping[str, object] | None:
    """The check-mode env file comparison, or None (a real deploy never sends one)."""
    raw = d.get("env_file_change")
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError(f"{d.get('name')!r}: env_file_change must be an object")
    return dict(raw)


@dataclass(frozen=True)
class Bundle:
    """A complete desired-state payload for one reconcile pass."""

    stack: str
    managed_label: str
    containers: tuple[ContainerSpec, ...]
    remove_orphans: bool = False
    config: ReconcilerConfig = ReconcilerConfig()


# The tunables a bundle may carry, each with the type it is parsed as. An
# unknown key is an error, not ignored: a typo (`stop_timout`) would otherwise
# leave the default in force while the operator believes the override applied.
_CONFIG_KEYS: Mapping[str, type] = {
    "stop_timeout": int,
    "healthcheck_timeout": float,
    "healthcheck_poll": float,
    "release_timeout": float,
    "log_flush_timeout": float,
}


def _config(raw: Any) -> ReconcilerConfig:
    """Build the ReconcilerConfig from the optional bundle ``config`` object.

    A missing object keeps every default, so a bundle from an older CLI stays
    valid. Every value must be a positive number; a bool is refused even
    though Python counts it as an int. ``stop_timeout`` must be a whole number
    because Docker takes it in whole seconds. The check runs at load time,
    before anything is observed or removed, like the healthcheck durations.
    """
    if raw is None:
        return ReconcilerConfig()
    if not isinstance(raw, Mapping):
        raise ValueError(f"config must be an object, got {type(raw).__name__}")
    extra = {"log_flush", "log_flush_unit", "log_flush_systemctl"}
    unknown = sorted(set(raw) - set(_CONFIG_KEYS) - extra)
    if unknown:
        raise ValueError(
            f"unknown config key {unknown[0]!r} (known: {', '.join(_CONFIG_KEYS)})"
        )
    values: dict[str, Any] = {}  # each value is checked against _CONFIG_KEYS below
    for key, value in raw.items():
        if key == "log_flush":
            if not isinstance(value, list) or not all(isinstance(n, str) for n in value):
                raise ValueError(f"config 'log_flush' must be a list of names, got {value!r}")
            values[key] = frozenset(value)
            continue
        if key == "log_flush_unit":
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", value):
                raise ValueError(f"config 'log_flush_unit' must be a unit name, got {value!r}")
            values[key] = value
            continue
        if key == "log_flush_systemctl":
            if not isinstance(value, str) or not re.fullmatch(r"/[A-Za-z0-9_./-]+", value):
                raise ValueError(
                    f"config 'log_flush_systemctl' must be an absolute path, got {value!r}"
                )
            values[key] = value
            continue
        kind = _CONFIG_KEYS[key]
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError(f"config {key!r} must be a positive number, got {value!r}")
        if kind is int and not isinstance(value, int):
            raise ValueError(f"config {key!r} must be a positive whole number, got {value!r}")
        if not value > 0 or value == float("inf"):
            raise ValueError(f"config {key!r} must be a positive number, got {value!r}")
        values[key] = kind(value)
    return ReconcilerConfig(**values)


def load_bundle(data: Mapping[str, Any]) -> Bundle:
    """Parse the JSON bundle dict into a typed Bundle."""
    raw = data.get("containers") or []
    return Bundle(
        stack=str(data.get("stack") or "bay"),
        managed_label=str(
            data.get("managed_label") or MANAGED_LABEL
        ),
        containers=tuple(spec_from_dict(c) for c in raw),
        remove_orphans=bool(data.get("remove_orphans", False)),
        config=_config(data.get("config")),
    )
