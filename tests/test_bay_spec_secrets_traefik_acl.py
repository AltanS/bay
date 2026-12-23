"""Tests for per-box secrets, DualWindowRotation, Traefik HA compiler, and Headscale ACLs."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from bay_spec import (
    ENVELOPE_ALG,
    BackendTarget,
    DualWindowRotation,
    SecretDecryptionError,
    TraefikRouteSpec,
    audit_acl_bidirectional,
    compile_headscale_acl,
    compile_traefik_dynamic_config,
    decrypt_secrets_for_box,
    encrypt_secrets_for_box,
    generate_box_keypair,
)


def test_per_box_secrets_round_trip_and_cross_box_replay_rejection() -> None:
    pub_a, priv_a = generate_box_keypair()
    _, priv_b = generate_box_keypair()

    secrets = {"DATABASE_URL": "postgres://app:demo@db/app", "API_KEY": "demo-api-value"}
    envelope = encrypt_secrets_for_box(secrets, pub_a, "box-a")

    assert envelope["alg"] == ENVELOPE_ALG
    assert envelope["box"] == "box-a"
    assert "demo-api-value" not in envelope["ciphertext"]

    # Correct box + key decrypts identically
    assert decrypt_secrets_for_box(envelope, priv_a, expected_box="box-a") == secrets

    # Replay onto box-b fails (box mismatch check)
    with pytest.raises(SecretDecryptionError, match="box mismatch"):
        decrypt_secrets_for_box(envelope, priv_a, expected_box="box-b")

    # Even if attacker rewrites the cleartext "box" field, AAD + HKDF binding rejects it!
    forged_envelope = {**envelope, "box": "box-b"}
    with pytest.raises(SecretDecryptionError, match="authentication failed"):
        decrypt_secrets_for_box(forged_envelope, priv_a, expected_box="box-b")

    # Wrong private key fails authentication
    with pytest.raises(SecretDecryptionError, match="authentication failed"):
        decrypt_secrets_for_box(envelope, priv_b, expected_box="box-a")

    # Corrupted ciphertext fails authentication
    corrupted = {**envelope, "ciphertext": "AAAA" + envelope["ciphertext"][4:]}
    with pytest.raises(SecretDecryptionError):
        decrypt_secrets_for_box(corrupted, priv_a, expected_box="box-a")


def test_dual_window_rotation_lifecycle() -> None:
    t0 = datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)
    rot = DualWindowRotation(active="secret-v1")
    assert rot.matches("secret-v1", now=t0) is True
    assert rot.matches("secret-v2", now=t0) is False

    rotated = rot.rotate("secret-v2", window_seconds=600, now=t0)
    assert rotated.active == "secret-v2"
    assert rotated.previous == "secret-v1"

    # Both active and previous accepted during window
    mid = t0 + timedelta(seconds=300)
    assert rotated.is_previous_valid(now=mid) is True
    assert rotated.matches("secret-v2", now=mid) is True
    assert rotated.matches("secret-v1", now=mid) is True
    assert rotated.accepted_values(now=mid) == ("secret-v2", "secret-v1")

    # After window expires, only active is accepted
    after = t0 + timedelta(seconds=601)
    assert rotated.is_previous_valid(now=after) is False
    assert rotated.matches("secret-v1", now=after) is False
    assert rotated.matches("secret-v2", now=after) is True
    assert rotated.accepted_values(now=after) == ("secret-v2",)

    # Dict round-trip
    assert DualWindowRotation.from_dict(rotated.to_dict()) == rotated


def test_traefik_multibox_ha_and_middlewares() -> None:
    routes = [
        # Equal-weight multi-box HA public route
        TraefikRouteSpec(
            domain="app.example.com",
            path_prefix="/",
            service_name="webapp",
            backends=(
                BackendTarget(url="http://webapp:8080", box="eu1", weight=1, health_path="/health"),
                BackendTarget(
                    url="http://100.64.0.12:8080", box="eu2", weight=1, health_path="/health"
                ),
            ),
            access="public",
        ),
        # Weighted canary split across boxes + VPN + Passkey ForwardAuth
        TraefikRouteSpec(
            domain="admin.example.com",
            path_prefix="/panel",
            service_name="admin",
            backends=(
                BackendTarget(url="http://admin:9000", box="eu1", weight=90, health_path="/ping"),
                BackendTarget(
                    url="http://100.64.0.12:9000", box="eu2", weight=10, health_path="/ping"
                ),
            ),
            access="tailnet",
            passkey_auth=True,
            passkey_forward_url="http://bay-passkey:4180/verify",
            middlewares=("rate-limit",),
        ),
    ]
    cfg = compile_traefik_dynamic_config(routes)
    http = cfg["http"]

    # Public HA route uses loadBalancer with both backends & healthCheck
    web_router = http["routers"]["webapp-router"]
    assert web_router["rule"] == "Host(`app.example.com`)"
    assert web_router["middlewares"] == ["bay-security-headers"]
    assert web_router["tls"] == {"certResolver": "letsencrypt"}

    web_lb = http["services"]["webapp-service"]["loadBalancer"]
    assert web_lb["servers"] == [
        {"url": "http://webapp:8080"},
        {"url": "http://100.64.0.12:8080"},
    ]
    assert web_lb["healthCheck"] == {"path": "/health", "interval": "10s", "timeout": "3s"}

    # Admin route has a path rule, Tailnet IPAllowList, Passkey ForwardAuth, custom middleware
    admin_router = http["routers"]["admin-router"]
    assert admin_router["rule"] == (
        "Host(`admin.example.com`) && (Path(`/panel`) || PathPrefix(`/panel/`))"
    )
    assert admin_router["middlewares"] == [
        "bay-security-headers",
        "bay-tailnet-allowlist",
        "admin-passkey",
        "rate-limit",
    ]
    assert "ipAllowList" in http["middlewares"]["bay-tailnet-allowlist"]
    assert (
        http["middlewares"]["admin-passkey"]["forwardAuth"]["address"]
        == "http://bay-passkey:4180/verify"
    )
    assert "headers" in http["middlewares"]["bay-security-headers"]

    # Distinct weights emit Traefik v3 weighted service + per-backend sub-services
    weighted = http["services"]["admin-service"]["weighted"]["services"]
    assert weighted == [
        {"name": "admin-service-b1", "weight": 90},
        {"name": "admin-service-b2", "weight": 10},
    ]
    assert http["services"]["admin-service-b1"]["loadBalancer"]["healthCheck"]["path"] == "/ping"


def test_headscale_acl_compiler_and_bidirectional_audit() -> None:
    boxes = {
        "eu1": {"tailnet_ip": "100.64.0.11", "tags": ["tag:box", "prod"]},
        "eu2": {"tailnet_ip": "100.64.0.12", "tags": ["tag:box", "prod"]},
        "db1": {"tailnet_ip": "100.64.0.20", "tags": ["tag:box", "db"]},
    }
    projects = [
        {
            "name": "webapp",
            "boxes": ["eu1", "eu2"],
            "ports": [8080],
            "allow": ["db1:5432"],
        }
    ]
    operators = [
        {"name": "alice", "user": "alice@example.com", "role": "admin"},
        {"name": "bob", "user": "bob@example.com", "role": "operator"},
    ]
    policy = compile_headscale_acl(
        boxes=boxes,
        projects=projects,
        operators=operators,
        tailnet_routes=[{"from": "eu1", "to": "db1", "ports": [5432], "bidirectional": True}],
    )

    assert policy["hosts"] == {
        "db1": "100.64.0.20",
        "eu1": "100.64.0.11",
        "eu2": "100.64.0.12",
    }
    assert "group:admins" in policy["groups"]
    assert "tag:prod" in policy["tagOwners"]

    # Compiled policy must pass bidirectional audit cleanly
    findings = audit_acl_bidirectional(
        policy,
        expected_peers=[("eu1", "eu2"), ("eu1", "db1")],
        boxes=boxes,
    )
    assert findings == []


def test_acl_audit_catches_inbound_and_outbound_half_listing_bugs() -> None:
    # Half-listed policy: eu1 -> eu2 exists, but eu2 -> eu1 is missing!
    # Plus eu3 only appears as dst (inbound_only) and ghost-box is undefined!
    broken_policy = {
        "hosts": {
            "eu1": "100.64.0.11",
            "eu2": "100.64.0.12",
            "eu3": "100.64.0.13",
        },
        "groups": {"group:ops": ["bob@example.com"]},
        "tagOwners": {"tag:box": ["group:ops"]},
        "acls": [
            {"action": "accept", "src": ["eu1"], "dst": ["eu2:8080"]},
            {"action": "accept", "src": ["group:ops"], "dst": ["eu3:443"]},
            {"action": "accept", "src": ["ghost-box"], "dst": ["eu1:443"]},
        ],
    }
    findings = audit_acl_bidirectional(broken_policy, expected_peers=[("eu1", "eu2")])
    kinds = {f["kind"] for f in findings}
    assert "missing_reverse_rule" in kinds
    assert "inbound_only" in kinds  # eu2 and eu3 have inbound but no outbound
    assert "undefined_principal" in kinds  # ghost-box not in hosts

    # Also test outbound_only half-listing
    outbound_only_policy = {
        "hosts": {"eu1": "100.64.0.11"},
        "groups": {},
        "tagOwners": {},
        "acls": [
            {"action": "accept", "src": ["eu1"], "dst": ["192.0.2.10:443"]},
        ],
    }
    out_findings = audit_acl_bidirectional(outbound_only_policy)
    assert any(f["kind"] == "outbound_only" and f["dst"] == "eu1" for f in out_findings)
