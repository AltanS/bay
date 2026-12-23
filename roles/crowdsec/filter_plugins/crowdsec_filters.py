"""Filters of the crowdsec role: sort and check its IP lists.

``ip_blocklist`` and ``crowdsec_trusted_ips`` come from group_vars by hand. One
wrong entry in a rendered nftables file stops the whole ruleset at the next
boot, and ``cscli allowlists add`` answers a wrong address with exit code 0. So
the role reads each entry with Python's ``ipaddress`` before it uses it.
"""

from __future__ import annotations

import ipaddress
import json
import re
from collections.abc import Iterable
from typing import Any

#: One address, with an optional prefix length. Refuses a netmask
#: (``/255.255.255.0``) and a zone (``fe80::1%eth0``): nft and cscli do too.
_SHAPE = re.compile(r"[0-9A-Fa-f:.]+(/[0-9]{1,3})?")

_Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def _network(entry: Any) -> _Network | None:
    """The network of one entry, or None when it is not an IP or a CIDR."""
    if not isinstance(entry, str) or not _SHAPE.fullmatch(entry):
        return None
    try:
        return ipaddress.ip_network(entry, strict=False)
    except ValueError:
        return None


def _text(entry: str, network: _Network) -> str:
    """The canonical text: an address stays an address, a CIDR loses its host bits."""
    return str(network) if "/" in entry else str(network.network_address)


def _entries(value: Any) -> list[Any]:
    if value is None:
        return []
    return list(value) if isinstance(value, (list, tuple)) else [value]


def crowdsec_ip_entries(value: Any) -> dict[str, list[str]]:
    """Sort a list of IPs and CIDRs.

    ``v4`` and ``v6`` hold every valid entry by family (for the nftables sets).
    ``addresses`` and ``ranges`` hold the same entries by kind (for cscli
    ``--ip`` and ``--range``). ``invalid`` holds the entries that are neither.
    Duplicates are dropped and the order is kept.
    """
    out: dict[str, list[str]] = {"v4": [], "v6": [], "addresses": [], "ranges": [], "invalid": []}
    for entry in _entries(value):
        network = _network(entry)
        if network is None:
            out["invalid"].append(repr(entry) if isinstance(entry, str) else str(entry))
            continue
        text = _text(entry, network)
        for key in (f"v{network.version}", "ranges" if "/" in text else "addresses"):
            if text not in out[key]:
                out[key].append(text)
    return out


def crowdsec_ip_conflicts(blocked: Any, trusted: Any) -> list[str]:
    """The pairs that are blocked and trusted at the same time, as readable text."""
    trusted_networks = [(e, n) for e in _entries(trusted) if (n := _network(e)) is not None]
    return [
        f"{entry} (blocked) and {trusted_entry} (trusted)"
        for entry in _entries(blocked)
        if (network := _network(entry)) is not None
        for trusted_entry, trusted_network in trusted_networks
        if network.version == trusted_network.version and network.overlaps(trusted_network)
    ]


def crowdsec_allowlist_changes(
    inspect_json: str | None, wanted: Iterable[str]
) -> dict[str, list[str]]:
    """What to add to and remove from an allowlist so that it holds ``wanted``.

    ``inspect_json`` is the output of ``cscli allowlists inspect <name> -o json``,
    or empty when the list does not exist. ``remove`` holds the values exactly
    as the list has them, because cscli matches the text.
    """
    items = (json.loads(inspect_json).get("items") or []) if (inspect_json or "").strip() else []
    current = [str(item["value"]) for item in items]
    want = crowdsec_ip_entries(list(wanted))
    names = want["addresses"] + want["ranges"]
    return {
        "add": [value for value in names if value not in current],
        "remove": [value for value in current if value not in names],
    }


class FilterModule:
    """Ansible entry point."""

    def filters(self) -> dict[str, Any]:
        return {
            "crowdsec_ip_entries": crowdsec_ip_entries,
            "crowdsec_ip_conflicts": crowdsec_ip_conflicts,
            "crowdsec_allowlist_changes": crowdsec_allowlist_changes,
        }
