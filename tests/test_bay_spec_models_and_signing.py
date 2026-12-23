"""Tests for bay_spec models, Ed25519 manifest signing, and manifest compiler."""
from __future__ import annotations

import importlib.util
from dataclasses import replace
from pathlib import Path

import pytest

from bay_reconcile.models import ContainerSpec
from bay_spec import (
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
    compile_box_manifest,
    compile_spec_hash,
    compute_env_sha256,
    generate_box_keypair,
    generate_signing_keypair,
    manifest_digest,
    sign_manifest,
    verify_manifest,
    verify_manifest_any,
)


def _load_v2_bay_spec_hash():
    """Load filter_plugins/bay_filters.py::bay_spec_hash for direct v2 parity verification."""
    repo_root = Path(__file__).resolve().parent.parent
    filters_path = repo_root / "filter_plugins" / "bay_filters.py"
    spec = importlib.util.spec_from_file_location("bay_filters_parity", filters_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.bay_spec_hash


def _sample_manifest() -> HostManifest:
    container = ContainerSpec(
        name="webapp",
        image="ghcr.io/example/webapp:1.2.3",
        type="service",
        config_hash="hash-placeholder-v3",
        env={"APP_ENV": "prod"},
        volumes=("webapp-data:/data",),
        networks=("bay-services",),
        ports=("127.0.0.1:8080:8080",),
        command=("gunicorn", "app:wsgi"),
        entrypoint=None,
        user="1000:1000",
        restart_policy="unless-stopped",
        mem_limit="512m",
        memswap_limit="1g",
        nano_cpus=1_500_000_000,
        shm_size=256 * 1024 * 1024,
        dns=("1.1.1.1",),
        network_ips={"bay-services": "172.20.0.10"},
        cap_drop=("ALL",),
        cap_add=("NET_BIND_SERVICE",),
        security_opt=("no-new-privileges:true",),
        read_only=True,
        tmpfs=("/tmp:size=64m",),
        labels={"bay.managed": "true", "com.bay.config-hash": "hash-placeholder-v3"},
        healthcheck={
            "test": ["CMD-SHELL", "curl -sf http://127.0.0.1:8080/health"],
            "interval": 10_000_000_000,
            "timeout": 3_000_000_000,
            "retries": 3,
        },
        log_driver="json-file",
        log_options={"max-size": "10m", "max-file": "3"},
        zero_downtime=True,
        build=False,
        release=("python", "manage.py", "migrate"),
    )
    return HostManifest(
        manifest_id="mf-test-001",
        fleet_name="demo-fleet",
        box_name="eu1",
        env="prod",
        fleet_commit="abc123def456",
        compiled_at="2026-12-06T20:00:00Z",
        bay_version="3.0.0",
        containers=(container,),
        env_files=(
            EnvFileSpec(
                service="webapp",
                path="/etc/bay/env/webapp.env",
                mode="0600",
                sha256=compute_env_sha256({"APP_ENV": "prod"}),
                plaintext={"APP_ENV": "prod"},
            ),
        ),
        config_files=(
            ConfigFileSpec(
                service="webapp",
                path="/etc/bay/config/webapp.conf",
                content="workers = 4\n",
                mode="0644",
            ),
        ),
        traefik_routes=(
            TraefikRouteSpec(
                domain="app.example.com",
                path_prefix="/",
                service_name="webapp",
                backends=(
                    BackendTarget(
                        url="http://webapp:8080",
                        box="eu1",
                        weight=1,
                        health_path="/health",
                    ),
                ),
                access="public",
                passkey_auth=False,
            ),
        ),
        egress_rules=(
            EgressRuleSpec(
                service="webapp",
                network="egress-webapp",
                source_ip="172.25.0.2",
                allow_cidrs=("192.0.2.0/24",),
                allow_domains=("api.example.com",),
                allow_ports=(443,),
            ),
        ),
        jobs=(
            JobSpec(
                name="nightly-cleanup",
                schedule="daily",
                command="python cleanup.py",
                service="webapp",
                container="webapp",
            ),
        ),
        backups=(
            BackupTargetSpec(
                name="pg-main",
                kind="postgres",
                container="postgres",
                databases=("appdb",),
                schedule="daily",
                pitr_wal_enabled=True,
                wal_archive_bucket="s3://backups.example.com/wal",
                restore_test_schedule="weekly",
            ),
        ),
        log_archives=(
            LogArchiveSpec(
                service="webapp",
                container="webapp",
                bucket="s3://logs.example.com",
                prefix="eu1/webapp",
            ),
        ),
        build_targets=(
            BuildTargetSpec(
                service="webapp",
                repo="example/webapp",
                branch="main",
                image_repo="ghcr.io/example/webapp",
                held_toml_hash="toml-v1",
                siblings=("webapp-worker",),
                webhook_secret_ref="webapp",
                zero_downtime=True,
            ),
        ),
        policy=PolicySpec(
            auto_allowed_risks=("low", "medium"),
            require_human_approval=("high", "critical"),
            max_auto_blast_radius=2,
            allow_agent_rollback=True,
        ),
    )


def test_host_manifest_json_round_trip() -> None:
    original = _sample_manifest()
    encoded = original.to_json(indent=2)
    restored = HostManifest.from_json(encoded)
    assert restored == original
    assert restored.schema_version == 3
    assert restored.backups[0].pitr_wal_enabled is True
    assert restored.backups[0].wal_archive_bucket == "s3://backups.example.com/wal"
    assert restored.backups[0].restore_test_schedule == "weekly"
    assert restored.build_targets[0].siblings == ("webapp-worker",)
    assert restored.policy.max_auto_blast_radius == 2


def test_host_manifest_rejects_unknown_schema_version() -> None:
    data = _sample_manifest().to_dict()
    data["schema_version"] = 99
    with pytest.raises(ValueError, match="unsupported manifest schema_version"):
        HostManifest.from_dict(data)


def test_ed25519_sign_verify_and_tamper_rejection() -> None:
    pub_b64, priv_b64 = generate_signing_keypair()
    other_pub_b64, _ = generate_signing_keypair()
    manifest = _sample_manifest()

    digest_before = manifest_digest(manifest)
    signed = sign_manifest(manifest, priv_b64, key_id="key-2026-01")
    assert signed.signature is not None
    assert signed.signer_key_id == "key-2026-01"
    assert verify_manifest(signed, pub_b64) is True

    # Digest ignores signature field, but includes signer_key_id
    unsigned_with_kid = replace(manifest, signer_key_id="key-2026-01")
    assert manifest_digest(signed) == manifest_digest(unsigned_with_kid)
    assert digest_before.startswith("sha256:")

    # Unsigned manifest fails closed
    assert verify_manifest(manifest, pub_b64) is False

    # Wrong public key fails closed
    assert verify_manifest(signed, other_pub_b64) is False

    # Tampering any field invalidates signature
    tampered_box = replace(signed, box_name="eu2")
    assert verify_manifest(tampered_box, pub_b64) is False

    tampered_policy = replace(signed, policy=replace(signed.policy, max_auto_blast_radius=99))
    assert verify_manifest(tampered_policy, pub_b64) is False

    tampered_key_id = replace(signed, signer_key_id="evil-key")
    assert verify_manifest(tampered_key_id, pub_b64) is False

    tampered_container = replace(
        signed,
        containers=(replace(signed.containers[0], image="evil.io/backdoor:latest"),),
    )
    assert verify_manifest(tampered_container, pub_b64) is False

    # Malformed signature / key never raises — returns False
    assert verify_manifest(replace(signed, signature="not-valid-base64!!!"), pub_b64) is False
    assert verify_manifest(signed, "not-valid-key!!!") is False


def test_verify_manifest_any_multisigner_revocation_and_legacy_fallback() -> None:
    alice_pub, alice_priv = generate_signing_keypair()
    bob_pub, bob_priv = generate_signing_keypair()
    legacy_pub, legacy_priv = generate_signing_keypair()
    rogue_pub, rogue_priv = generate_signing_keypair()
    del rogue_pub

    base = _sample_manifest()
    signers = {
        "malformed": "not-valid-base64!!!",
        "alice-laptop": alice_pub,
        "bob-workstation": bob_pub,
    }

    # Fail-closed on empty/missing signature even with keys configured
    assert verify_manifest_any(base, signers, fallback_public_key_b64=legacy_pub) == (False, "")

    # Direct signer_key_id lookup in authorized_signers
    alice_signed = sign_manifest(base, alice_priv, key_id="alice-laptop")
    assert verify_manifest_any(alice_signed, signers, fallback_public_key_b64=legacy_pub) == (
        True,
        "alice-laptop",
    )

    # Iteration match when signer_key_id is omitted or does not match the map key
    bob_no_kid = sign_manifest(base, bob_priv, key_id="")
    assert verify_manifest_any(bob_no_kid, signers) == (True, "bob-workstation")

    bob_alias_kid = sign_manifest(base, bob_priv, key_id="different-hint")
    assert verify_manifest_any(bob_alias_kid, signers) == (True, "bob-workstation")

    # Legacy fallback key when signer is not in authorized_signers: the claimed name is
    # not reported, because nothing proves it
    legacy_with_kid = sign_manifest(base, legacy_priv, key_id="fleet-legacy")
    assert verify_manifest_any(legacy_with_kid, signers, fallback_public_key_b64=legacy_pub) == (
        True,
        "default",
    )
    legacy_without_kid = sign_manifest(base, legacy_priv, key_id="")
    assert verify_manifest_any(legacy_without_kid, {}, fallback_public_key_b64=legacy_pub) == (
        True,
        "default",
    )

    # Unknown signer fails closed
    rogue_signed = sign_manifest(base, rogue_priv, key_id="alice-laptop")
    assert verify_manifest_any(rogue_signed, signers, fallback_public_key_b64=legacy_pub) == (
        False,
        "",
    )

    # Tampered manifest fails closed
    tampered = replace(alice_signed, box_name="eu9")
    assert verify_manifest_any(tampered, signers, fallback_public_key_b64=legacy_pub) == (False, "")

    # Revoking bob blocks bob while keeping alice valid
    after_revoke = {"alice-laptop": alice_pub}
    assert verify_manifest_any(bob_no_kid, after_revoke) == (False, "")
    assert verify_manifest_any(alice_signed, after_revoke) == (True, "alice-laptop")


def test_compile_spec_hash_matches_v2_bay_spec_hash() -> None:
    v2_hash = _load_v2_bay_spec_hash()
    raw_spec = {
        "name": "api",
        "image": "ghcr.io/example/api:2.0.0",
        "type": "service",
        "zero_downtime": True,
        "build": False,
        "release": "python migrate.py",
        "restart_policy": "unless-stopped",
        "networks": ["bay-services"],
        "volumes": ["api-data:/var/lib/api"],
        "mem_limit": "512m",
        "labels": {
            "bay.managed": "true",
            "com.bay.config-hash": "should-be-ignored",
            "traefik.enable": "true",
        },
    }
    env_digest = compute_env_sha256({"PORT": "8080", "MODE": "prod"})
    assert compile_spec_hash(raw_spec) == v2_hash(raw_spec)
    assert compile_spec_hash(raw_spec, env_digest=env_digest) == v2_hash(raw_spec, env_digest)

    # Also verify ContainerSpec hashing excludes hash label and transient fields
    c1 = ContainerSpec(
        name="api",
        image="ghcr.io/example/api:2.0.0",
        type="service",
        config_hash="",
        networks=("bay-services",),
        labels={"bay.managed": "true"},
        zero_downtime=False,
        release="echo one",
    )
    c2 = replace(
        c1,
        zero_downtime=True,
        release="echo two",
        labels={"bay.managed": "true", "com.bay.config-hash": "ignored"},
    )
    assert compile_spec_hash(c1, env_digest=env_digest) == compile_spec_hash(
        c2, env_digest=env_digest
    )


def test_compile_box_manifest_multibox_ha_and_encryption() -> None:
    box_pub, _ = generate_box_keypair()
    sign_pub, sign_priv = generate_signing_keypair()

    boxes = {
        "eu1": {"tailnet_ip": "100.64.0.11"},
        "eu2": {"tailnet_ip": "100.64.0.12"},
    }
    projects = [
        {
            "name": "storefront",
            "image": "ghcr.io/example/storefront:3.1.0",
            "boxes": ["eu1", "eu2"],
            "replicas": 2,
            "port": 3000,
            "domain": "shop.example.com",
            "health_path": "/healthz",
            "access": "public",
            "zero_downtime": True,
            "env": {"PUBLIC_URL": "https://shop.example.com"},
        },
        {
            "name": "only-on-eu2",
            "image": "ghcr.io/example/worker:1.0.0",
            "boxes": ["eu2"],
        },
    ]
    manifest = compile_box_manifest(
        fleet_name="prod-fleet",
        box_name="eu1",
        env="prod",
        projects=projects,
        boxes=boxes,
        secrets={"storefront": {"DB_PASSWORD": "demo-password-value"}},
        fleet_commit="deadbeef1234",
        box_public_key_b64=box_pub,
        signing_private_key_b64=sign_priv,
        signer_key_id="ci-key-1",
    )

    assert verify_manifest(manifest, sign_pub) is True
    # Only eu1 containers are compiled (2 replicas of storefront, not only-on-eu2)
    assert [c.name for c in manifest.containers] == ["storefront-1", "storefront-2"]
    # Secrets are sealed for eu1 and NOT present in plaintext in manifest
    assert len(manifest.env_files) == 1
    assert manifest.env_files[0].plaintext == {}
    assert manifest.env_files[0].encrypted_box_payload is not None
    assert manifest.env_files[0].encrypted_box_payload["box"] == "eu1"
    assert all(c.env == {} for c in manifest.containers)
    # Traefik route contains both local replicas AND cross-box peer backend on eu2
    assert len(manifest.traefik_routes) == 1
    urls = [b.url for b in manifest.traefik_routes[0].backends]
    assert urls == [
        "http://storefront-1:3000",
        "http://storefront-2:3000",
        "http://100.64.0.12:3000",
    ]
