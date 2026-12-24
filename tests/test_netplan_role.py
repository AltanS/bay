"""Tests for the ``netplan`` role template rendering.

On ``/32`` point-to-point topologies (e.g. Hetzner Cloud), the gateway lives
outside the host prefix. Without ``on-link: true`` (``GatewayOnLink=true`` in
systemd-networkd), reconfiguring the interface races adding the default route
against the ``/32`` link route and fails with
``Nexthop has invalid gateway. Network is unreachable``, leaving the interface
in ``routable (failed)`` with no IPv4 default route.
"""

from __future__ import annotations

from pathlib import Path

import jinja2
import yaml

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "roles" / "netplan" / "templates" / "51-static.yaml.j2"


def _render(**overrides: object) -> dict:
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    env.filters["to_yaml"] = lambda value: yaml.safe_dump(
        value, default_flow_style=True
    ).strip()
    vars_: dict[str, object] = {
        "netplan_interface": "eth0",
        "netplan_mac": "02:00:00:00:00:01",
        "netplan_address": "203.0.113.10",
        "netplan_prefix_length": 32,
        "netplan_gateway": "172.31.1.1",
        "netplan_dns_servers": ["185.12.64.1", "185.12.64.2"],
    }
    vars_.update(overrides)
    rendered = env.from_string(TEMPLATE.read_text(encoding="utf-8")).render(**vars_)
    return yaml.safe_load(rendered)


def test_default_route_sets_on_link_for_slash32_gateway() -> None:
    doc = _render()
    eth0 = doc["network"]["ethernets"]["eth0"]
    routes = eth0["routes"]

    assert {"to": "172.31.1.1/32", "scope": "link"} in routes
    default_routes = [r for r in routes if r.get("to") == "default"]
    assert default_routes == [
        {"to": "default", "via": "172.31.1.1", "on-link": True}
    ]
