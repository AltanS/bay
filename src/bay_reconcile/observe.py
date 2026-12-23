"""Pure observation helpers: docker attrs -> ContainerState.

The single batched ``list(all=True)`` happens in the SDK client (S4); this
module is the pure, testable parsing + port normalization it delegates to.
The port logic mirrors the ``bay_port_binding_tuple`` / ``bay_port_spec_tuple``
Ansible filters exactly — parity oracle: ``tests/test_port_drift.py``.
"""
from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

from .models import ContainerState

HASH_LABEL = "com.bay.config-hash"
MANAGED_LABEL = "bay.managed"
STACK_LABEL = "bay.stack"

# Pre-1.0 label spellings. Containers created before the pre-1.0 rename
# carry these and nothing else; discovery, config-hash comparison and orphan
# collection all read them as a fallback so a renamed fleet neither loses
# track of running containers nor recreates every one of them on the first
# post-rename deploy. New containers are only ever stamped with the new keys.
# Both tags below are dual-read only; removal is deferred to a future major
# release, not v1.1 (see docs/rename-map.md).
LEGACY_HASH_LABEL = "com.argo.config-hash"  # kept-argo: dual-read
LEGACY_MANAGED_LABEL = "argo.managed"  # kept-argo: dual-read


#: ``[<ip>:]<host>:<container>[/<proto>]``. An IPv6 address needs brackets,
#: because its colons cannot be told from the ones between the ports.
_PORT_SPEC = re.compile(
    r"(?:(?:\[(?P<v6>[^\[\]]+)\]|(?P<ip>[^:\[\]]*)):)?"
    r"(?P<host>\d+(?:-\d+)?)?:"
    r"(?P<ctr>\d+(?:-\d+)?)(?P<proto>/(?:tcp|udp|sctp))?",
    re.IGNORECASE,
)


class PortSpec(NamedTuple):
    """One published port. ``host_ip`` is "" for every interface."""

    host_ip: str
    host_port: str
    container_port: str  # with its protocol, e.g. "5432/tcp"

    @property
    def binding(self) -> str:
        """'<ip>:<host_port>', the form :func:`port_binding_tuple` gives for a live container."""
        return f"{self.host_ip or '0.0.0.0'}:{self.host_port}"


def _ip(address: str) -> str:
    """An IPv6 address in its short form, so two spellings compare equal; others as they are."""
    if ":" not in address:
        return address
    try:
        return ipaddress.IPv6Address(address.strip("[]")).compressed
    except ValueError:
        return address


def parse_port_spec(spec: object) -> PortSpec:
    """A compose-style port spec -> its parts. Raises ValueError when it does not parse.

    "5432:5432"            -> ("", "5432", "5432/tcp")
    "127.0.0.1:53:53/udp"  -> ("127.0.0.1", "53", "53/udp")
    "[::1]:80:80"          -> ("::1", "80", "80/tcp")

    A spec that does not parse used to be dropped, so the container came up
    without the port and nobody was told.
    """
    text = str(spec).strip()
    match = _PORT_SPEC.fullmatch(text)
    if match is None:
        raise ValueError(
            f"port {text!r} is not [<ip>:]<host port>:<container port>[/tcp|udp|sctp]"
            " (put an IPv6 address in brackets, such as [::1]:80:80)"
        )
    host_ip = match["ip"] or ""
    if match["v6"]:
        try:
            host_ip = ipaddress.IPv6Address(match["v6"]).compressed
        except ValueError as exc:
            raise ValueError(f"port {text!r}: {match['v6']!r} is not an IPv6 address") from exc
    proto = (match["proto"] or "/tcp").lower()
    return PortSpec(host_ip, match["host"] or "", f"{match['ctr']}{proto}")


def port_binding_tuple(entry: Mapping[str, Any]) -> str:
    """A docker PortBindings entry -> '<ip>:<port>'.

    {"HostIp": "100.64.0.1", "HostPort": "5432"} -> "100.64.0.1:5432"
    {"HostIp": "",            "HostPort": "5432"} -> "0.0.0.0:5432"
    """
    if not isinstance(entry, Mapping):
        return ""
    host_ip = _ip(str(entry.get("HostIp") or "").strip()) or "0.0.0.0"
    host_port = str(entry.get("HostPort") or "").strip()
    return f"{host_ip}:{host_port}"


def port_spec_tuple(spec: object) -> str:
    """A compose-style port spec -> '<ip>:<host_port>'.

    "5432:5432"            -> "0.0.0.0:5432"
    "127.0.0.1:5432:5432"  -> "127.0.0.1:5432"
    "100.64.0.1:5432:5432" -> "100.64.0.1:5432"
    "[::1]:5432:5432"      -> "::1:5432"

    Raises ValueError for anything else, like :func:`parse_port_spec`.
    """
    if spec is None:
        return ""
    s = str(spec).strip()
    if not s:
        return ""
    if ":" not in s:
        return f"0.0.0.0:{s}"
    return parse_port_spec(s).binding


def parse_port_specs(ports: Sequence[object]) -> tuple[PortSpec, ...]:
    """Every published port of a container once, in order. An empty entry is no port.

    Raises ValueError for the first entry that does not parse.
    """
    parsed = (parse_port_spec(p) for p in ports if p is not None and str(p).strip())
    return tuple(dict.fromkeys(parsed))


def desired_port_tuples(ports: Sequence[str]) -> tuple[str, ...]:
    """Normalized, sorted host-binding tuples for a spec's desired ports."""
    return tuple(sorted(p.binding for p in parse_port_specs(ports)))


def volume_tuple(spec: object) -> str:
    """A docker bind spec -> '<source>:<target>:<mode>', the mode normalized.

    Docker treats a missing mode as ``rw`` and reports binds either way, so
    ``data:/data`` and ``data:/data:rw`` are the same mount. The order of the
    mode flags does not matter either:

    "data:/data"       -> "data:/data:rw"
    "data:/data:rw"    -> "data:/data:rw"
    "data:/data:z,rw"  -> "data:/data:rw,z"
    "data:/data:ro"    -> "data:/data:ro"
    "/data"            -> ":/data:rw"      (anonymous volume, no source)
    """
    if spec is None:
        return ""
    s = str(spec).strip()
    if not s:
        return ""
    parts = s.split(":")
    if len(parts) == 1:
        source, target, mode = "", parts[0], ""
    elif len(parts) == 2:
        source, target, mode = parts[0], parts[1], ""
    else:
        source, target, mode = parts[0], parts[1], ":".join(parts[2:])
    flags = {f.strip() for f in mode.split(",") if f.strip()}
    if not flags & {"ro", "rw"}:
        flags.add("rw")
    return f"{source}:{target}:{','.join(sorted(flags))}"


def volume_tuples(specs: Sequence[object]) -> tuple[str, ...]:
    """Normalized, sorted bind specs, for comparing the wanted mounts with the observed ones."""
    return tuple(sorted(t for t in (volume_tuple(v) for v in specs) if t))


def observed_port_tuples(port_bindings: Mapping[str, Any] | None) -> tuple[str, ...]:
    """Normalized, sorted host-binding tuples from HostConfig.PortBindings."""
    if not port_bindings:
        return ()
    out: list[str] = []
    for entries in port_bindings.values():
        for entry in entries or []:
            t = port_binding_tuple(entry)
            if t:
                out.append(t)
    return tuple(sorted(out))


def parse_state(
    attrs: Mapping[str, Any],
    *,
    managed_label: str,
    hash_label: str = HASH_LABEL,
    local_image_id: str | None = None,
) -> ContainerState:
    """Parse one docker inspect/list attrs dict into a ContainerState.

    Both the managed flag and the config hash are dual-read: a container
    stamped only with the pre-1.0 label keys is still reported as managed and
    still yields its config hash, so the planner NoOps it instead of
    recreating the entire fleet after the rename.

    ``Config.Image`` is the REFERENCE the container was started with (a tag);
    the top-level ``Image`` is the resolved image ID it actually runs. Only the
    second one changes when a floating tag is rebuilt, so both are recorded.
    ``local_image_id`` is what that reference resolves to on the host today. It
    cannot be read from ``attrs``, so the caller looks it up. None means "not
    present locally", which the planner reads as no evidence of change.
    """
    config = attrs.get("Config") or {}
    labels = config.get("Labels") or {}
    state = attrs.get("State") or {}
    health = (state.get("Health") or {}).get("Status")
    host_config = attrs.get("HostConfig") or {}
    return ContainerState(
        name=str(attrs.get("Name") or "").lstrip("/"),
        exists=True,
        image=config.get("Image"),
        # Both label reads below fall back to the pre-1.0 key (remove in a
        # future major release, not v1.1 as previously noted here).
        config_hash=labels.get(hash_label, labels.get(LEGACY_HASH_LABEL)),
        status=state.get("Status"),
        health=health,
        managed=managed_label in labels or LEGACY_MANAGED_LABEL in labels,
        restart_count=int(attrs.get("RestartCount") or 0),
        port_bindings=observed_port_tuples(host_config.get("PortBindings")),
        image_id=attrs.get("Image") or None,
        local_image_id=local_image_id or None,
        env=_env_dict(config.get("Env")),
        labels={str(k): str(v) for k, v in labels.items()},
        volumes=(
            tuple(sorted(str(b) for b in host_config["Binds"]))
            if isinstance(host_config.get("Binds"), list)
            else None
        ),
        memory=_int_or_none(host_config.get("Memory")),
        memory_swap=_int_or_none(host_config.get("MemorySwap")),
        nano_cpus=_int_or_none(host_config.get("NanoCpus")),
        shm_size=_int_or_none(host_config.get("ShmSize")),
        dns=_dns_tuple(host_config),
        networks=_networks(attrs.get("NetworkSettings")),
        stack=str(labels.get(STACK_LABEL) or "") or None,
    )


def _networks(settings: object) -> dict[str, str] | None:
    """NetworkSettings.Networks as ``{name: fixed IPv4 address or ""}``; None if not reported."""
    if not isinstance(settings, Mapping):
        return None
    raw = settings.get("Networks")
    if raw is None:
        return None if "Networks" not in settings else {}
    if not isinstance(raw, Mapping):
        return None
    out: dict[str, str] = {}
    for name, endpoint in raw.items():
        ipam = (endpoint or {}).get("IPAMConfig") if isinstance(endpoint, Mapping) else None
        address = (ipam or {}).get("IPv4Address") if isinstance(ipam, Mapping) else None
        out[str(name)] = str(address or "")
    return out


def _dns_tuple(host_config: Mapping[str, Any]) -> tuple[str, ...] | None:
    """HostConfig.Dns as a tuple. Docker reports null or [] for none; None if the key is absent."""
    if "Dns" not in host_config:
        return None
    raw = host_config["Dns"]
    if raw is None:
        return ()
    if not isinstance(raw, list):
        return None
    return tuple(str(a) for a in raw)


def _int_or_none(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _env_dict(env: object) -> dict[str, str] | None:
    """docker's ``Config.Env`` list (``KEY=value``) -> dict. None when absent."""
    if not isinstance(env, list):
        return None
    out: dict[str, str] = {}
    for item in env:
        key, _, value = str(item).partition("=")
        out[key] = value
    return out
