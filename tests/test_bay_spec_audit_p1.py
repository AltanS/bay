"""Regression tests for the bay_spec findings of the 2026-12 audit.

P1-29 to P1-32, the compiler half of P1-35 (access modes) and the path rule of P3-10.
"""
from __future__ import annotations

import json
import re
from typing import Any

import pytest

from bay_reconcile.models import ContainerSpec
from bay_spec import (
    BackendTarget,
    EgressRuleSpec,
    HostManifest,
    TraefikRouteSpec,
    audit_acl_bidirectional,
    compile_box_manifest,
    compile_headscale_acl,
    compile_traefik_dynamic_config,
    generate_signing_keypair,
    sign_manifest,
    verify_manifest,
    verify_manifest_any,
)

BOXES = {
    "eu1": {"tailnet_ip": "100.64.0.11"},
    "db1": {"tailnet_ip": "100.64.0.20"},
}


def _manifest(**over: Any) -> HostManifest:
    base: dict[str, Any] = {
        "manifest_id": "mf-1",
        "fleet_name": "demo",
        "box_name": "eu1",
        "env": "prod",
        "fleet_commit": "abc123",
        "compiled_at": "2026-12-06T20:00:00Z",
    }
    return HostManifest(**{**base, **over})


def _on_the_box(manifest: HostManifest) -> HostManifest:
    """The manifest as bayd sees it: sent as JSON, then parsed."""
    return HostManifest.from_dict(json.loads(json.dumps(manifest.to_dict())))


# --- P1-29: the CLI signs what the box verifies ---------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [
        {"shm_size": "256m"},
        {"mem_limit": 536870912},
        {"user": 1000},
        {"healthcheck": {"test": ["CMD", "true"], "interval": "5s"}},
    ],
    ids=["shm_size", "mem_limit", "user", "interval"],
)
def test_p1_29_a_raw_value_verifies_after_the_round_trip(extra: dict[str, Any]) -> None:
    public, private = generate_signing_keypair()
    spec = ContainerSpec("web", "acme/web:1", "service", "hash-1", **extra)
    signed = sign_manifest(_manifest(containers=(spec,)), private, "ci")

    received = _on_the_box(signed)
    assert verify_manifest(received, public)
    assert received == signed
    assert received.containers[0].config_hash == "hash-1"


def test_p1_29_a_change_after_the_signature_still_fails() -> None:
    public, private = generate_signing_keypair()
    signed = sign_manifest(_manifest(), private, "ci")
    sent = {**signed.to_dict(), "env": "staging"}
    assert not verify_manifest(HostManifest.from_dict(sent), public)


# --- P1-30: an explicit empty list is not "not set" -----------------------------------------


def _route(**over: Any) -> dict[str, Any]:
    backend = {"url": "http://web:8080"}
    return {"domain": "app.example.com", "service_name": "web", "backends": [backend], **over}


@pytest.mark.parametrize(
    ("given", "expected"),
    [({"entrypoints": []}, ()), ({}, ("websecure",)), ({"entrypoints": None}, ("websecure",))],
)
def test_p1_30_entrypoints(given: dict[str, Any], expected: tuple[str, ...]) -> None:
    route = TraefikRouteSpec.from_dict(_route(**given))
    assert route.entrypoints == expected
    (received,) = _on_the_box(_manifest(traefik_routes=(route,))).traefik_routes
    assert received.entrypoints == expected


@pytest.mark.parametrize(
    ("given", "expected"),
    [({"allow_ports": []}, ()), ({}, (443,)), ({"allow_ports": None}, (443,))],
)
def test_p1_30_allow_ports(given: dict[str, Any], expected: tuple[int, ...]) -> None:
    rule = EgressRuleSpec.from_dict({"service": "web", **given})
    assert rule.allow_ports == expected
    (received,) = _on_the_box(_manifest(egress_rules=(rule,))).egress_rules
    assert received.allow_ports == expected


def test_p1_30_no_entrypoint_means_no_router() -> None:
    """Traefik reads ``entryPoints: []`` as every default entry point."""
    open_route = TraefikRouteSpec.from_dict(_route())
    closed = TraefikRouteSpec.from_dict(_route(service_name="closed", entrypoints=[]))
    http = compile_traefik_dynamic_config([open_route, closed])["http"]
    assert list(http["routers"]) == ["web-router"]
    assert list(http["services"]) == ["web-service"]


def _compile(**project: Any) -> HostManifest:
    base = {"name": "web", "image": "acme/web:1", "domain": "app.example.com", "box": "eu1"}
    return compile_box_manifest(
        fleet_name="demo", box_name="eu1", env="prod", projects=[{**base, **project}]
    )


def test_p1_30_the_compiler_keeps_an_empty_list() -> None:
    assert _compile(entrypoints=[]).traefik_routes[0].entrypoints == ()
    assert _compile().traefik_routes[0].entrypoints == ("websecure",)


@pytest.mark.parametrize("empty", [[], "", [" "]])
def test_p1_30_empty_acl_ports_raise(empty: object) -> None:
    route = {"from": "eu1", "to": "db1", "ports": empty}
    allow = {"to": "db1", "ports": empty}
    operator = {"user": "ops@example.com", "boxes": ["eu1"], "ports": empty}
    with pytest.raises(ValueError, match="ports is empty"):
        compile_headscale_acl(BOXES, [], [], [route])
    with pytest.raises(ValueError, match="ports is empty"):
        compile_headscale_acl(BOXES, [{"name": "web", "boxes": ["eu1"], "allow": [allow]}], [])
    with pytest.raises(ValueError, match="ports is empty"):
        compile_headscale_acl(BOXES, [], [operator])


# --- P1-31: principals with a colon in their name -------------------------------------------


def _rules(policy: dict[str, Any]) -> list[str]:
    return [f"{','.join(r['src'])} -> {','.join(r['dst'])}" for r in policy["acls"]]


#: token -> (as a source, as a destination without ports of its own from the route)
PRINCIPALS = [
    ("tag:agent", "tag:agent", "tag:agent:*"),
    ("tag:agent:22", "tag:agent", "tag:agent:22"),
    ("group:ops:*", "group:ops", "group:ops:*"),
    ("100.64.0.1:443", "100.64.0.1", "100.64.0.1:443"),
    ("[fd7a::1]:443", "fd7a::1", "[fd7a::1]:443"),
    ("fd7a::1", "fd7a::1", "[fd7a::1]:*"),
    ("tag:agent:80,8000-8010", "tag:agent", "tag:agent:80,8000-8010"),
]


@pytest.mark.parametrize(("token", "source", "destination"), PRINCIPALS)
def test_p1_31_route_forward_and_reverse(token: str, source: str, destination: str) -> None:
    there = compile_headscale_acl(BOXES, [], [], [{"from": "eu1", "to": token}])
    assert _rules(there) == [f"eu1 -> {destination}", f"{source} -> eu1:*"]
    back = compile_headscale_acl(BOXES, [], [], [{"from": token, "to": "eu1"}])
    assert _rules(back) == [f"{source} -> eu1:*", f"eu1 -> {destination}"]


@pytest.mark.parametrize(("token", "source", "destination"), PRINCIPALS)
def test_p1_31_allow_and_operator_access(token: str, source: str, destination: str) -> None:
    project = {"name": "web", "boxes": ["eu1"], "allow": [token]}
    assert _rules(compile_headscale_acl(BOXES, [project], [])) == [f"eu1 -> {destination}"]
    operator = {"user": "ops@example.com", "role": "admin", "access": [token]}
    rules = _rules(compile_headscale_acl(BOXES, [], [operator]))
    assert f"ops@example.com -> {destination}" in rules


def test_p1_31_the_ports_of_a_route_reach_a_tag() -> None:
    route = {"from": "eu1", "to": "tag:agent", "ports": [22, 443], "bidirectional": False}
    assert _rules(compile_headscale_acl(BOXES, [], [], [route])) == ["eu1 -> tag:agent:22,443"]


def test_p1_31_every_destination_names_its_ports() -> None:
    routes = [{"from": "eu1", "to": token} for token, _, _ in PRINCIPALS]
    policy = compile_headscale_acl(BOXES, [], [], routes)
    for rule in policy["acls"]:
        assert all(re.search(r":(\*|[\d,-]+)$", dst) for dst in rule["dst"]), rule
        assert "tag" not in rule["src"]


def test_p1_31_a_single_source_is_not_read_letter_by_letter() -> None:
    project = {"name": "web", "boxes": ["eu1"], "allow": [{"from": "eu1", "to": "db1:5432"}]}
    assert _rules(compile_headscale_acl(BOXES, [project], [])) == ["eu1 -> db1:5432"]


def test_p1_31_the_audit_knows_the_same_principals() -> None:
    policy = compile_headscale_acl(
        {**BOXES, "eu1": {**BOXES["eu1"], "tags": ["agent"]}},
        [],
        [{"user": "ops@example.com", "role": "admin"}],
        [{"from": "eu1", "to": "tag:agent"}, {"from": "eu1", "to": "[fd7a::1]:443"}],
    )
    kinds = {f["kind"] for f in audit_acl_bidirectional(policy)}
    assert "undefined_principal" not in kinds


# --- P1-32: the signer that is reported -----------------------------------------------------


def test_p1_32_the_fallback_key_never_confirms_a_claimed_name() -> None:
    public, private = generate_signing_keypair()
    other, _ = generate_signing_keypair()
    signed = sign_manifest(_manifest(), private, "alice")
    assert verify_manifest_any(signed, {}, fallback_public_key_b64=public) == (True, "default")
    assert verify_manifest_any(signed, {"alice": other}, fallback_public_key_b64=public) == (
        True,
        "default",
    )
    assert verify_manifest_any(signed, {"alice": public}) == (True, "alice")


# --- P1-35 (compiler half): access modes ----------------------------------------------------


@pytest.mark.parametrize("mode", ["password", "Public", "vpnn", ""])
def test_p1_35_an_unknown_access_mode_raises(mode: str) -> None:
    with pytest.raises(ValueError, match="'web': access mode"):
        _compile(access=mode)
    with pytest.raises(ValueError, match="'web': access mode"):
        _compile(access=mode, domain="")


def test_p1_35_known_access_modes() -> None:
    assert _compile(access="internal").traefik_routes == ()
    assert _compile().traefik_routes[0].access == "public"
    for mode in ("public", "vpn", "tailnet"):
        assert _compile(access=mode).traefik_routes[0].access == mode


# --- P3-10: a path prefix ends at a segment -------------------------------------------------


def _matches(rule: str, path: str) -> bool:
    """Traefik's ``Path`` and ``PathPrefix`` matchers of one compiled rule."""
    exact = re.findall(r"(?<![A-Za-z])Path\(`([^`]+)`\)", rule)
    prefixes = re.findall(r"PathPrefix\(`([^`]+)`\)", rule)
    if not exact and not prefixes:
        return True
    return path in exact or any(path.startswith(p) for p in prefixes)


@pytest.mark.parametrize(
    ("prefix", "inside", "outside"),
    [
        ("/api", ["/api", "/api/", "/api/x"], ["/api-admin", "/apix", "/"]),
        ("/api/", ["/api/", "/api/x"], ["/api", "/api-admin"]),
        ("/", ["/", "/api-admin"], []),
    ],
)
def test_p3_10_path_prefix(prefix: str, inside: list[str], outside: list[str]) -> None:
    route = TraefikRouteSpec(
        domain="app.example.com",
        path_prefix=prefix,
        service_name="web",
        backends=(BackendTarget(url="http://web:8080"),),
    )
    rule = compile_traefik_dynamic_config([route])["http"]["routers"]["web-router"]["rule"]
    assert rule.startswith("Host(`app.example.com`)")
    assert all(_matches(rule, p) for p in inside), rule
    assert not any(_matches(rule, p) for p in outside), rule


def test_p3_10_the_rule_text() -> None:
    route = TraefikRouteSpec.from_dict(_route(path_prefix="/api"))
    http = compile_traefik_dynamic_config([route])["http"]
    assert http["routers"]["web-router"]["rule"] == (
        "Host(`app.example.com`) && (Path(`/api`) || PathPrefix(`/api/`))"
    )
