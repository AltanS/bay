"""Tests for bayd HostReconciler, v2 zero-restart adoption, forensics, telemetry, and config."""
from __future__ import annotations

import json
import stat
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from bay_reconcile.models import ContainerSpec, ContainerState, ReconcilerConfig
from bay_spec import (
    BackupTargetSpec,
    EgressRuleSpec,
    HostManifest,
    JobSpec,
    LogArchiveSpec,
    PolicySpec,
    compile_box_manifest,
    generate_box_keypair,
    generate_signing_keypair,
    sign_manifest,
)
from bayd import (
    BaydConfig,
    HostReconciler,
    ManifestVerificationError,
    SignatureVerificationError,
    StateStore,
    TelemetryRegistry,
    capture_forensics,
    list_forensics,
    load_config,
    load_forensic,
    scrub_logs,
    should_auto_rollback,
)


class FakeDockerClient:
    """In-memory DockerClient with optional forensics/log/image-tag hooks."""

    def __init__(self) -> None:
        self.containers: dict[str, ContainerState] = {}
        self.created_specs: dict[str, ContainerSpec] = {}
        self.raw_attrs: dict[str, dict[str, Any]] = {}
        self.container_logs: dict[str, str] = {}
        self.fail_on_create: set[str] = set()
        self.unhealthy_canaries: set[str] = set()
        self.pulled: list[str] = []
        self.calls: list[tuple[str, str]] = []
        self.tags_by_image_id: dict[str, list[str]] = {}

    def observe(self, managed_label: str) -> dict[str, ContainerState]:
        del managed_label
        return dict(self.containers)

    def create(self, spec: ContainerSpec, *, name_override: str | None = None) -> None:
        name = name_override or spec.name
        self.calls.append(("create", name))
        if spec.name in self.fail_on_create or name in self.fail_on_create:
            self.containers[name] = ContainerState(
                name=name,
                exists=True,
                image=spec.image,
                config_hash=spec.config_hash,
                status="exited",
                health="unhealthy",
                managed=True,
                restart_count=2,
            )
            self.raw_attrs[name] = {"State": {"ExitCode": 137, "OOMKilled": True}}
            self.container_logs[name] = (
                "starting app\n"
                "DB_PASSWORD=super-secret-value\n"
                "Fatal: out of memory for user alice@example.com\n"
            )
            raise RuntimeError(f"container {name} failed to start")
        health = "unhealthy" if name in self.unhealthy_canaries else "healthy"
        self.created_specs[name] = spec
        self.containers[name] = ContainerState(
            name=name,
            exists=True,
            image=spec.image,
            config_hash=spec.config_hash,
            status="running",
            health=health,
            managed=True,
            restart_count=0,
            image_id=f"sha256:{'a' * 64}",
            local_image_id=f"sha256:{'a' * 64}",
            env=dict(spec.env),
            labels=dict(spec.labels),
        )

    def start(self, name: str) -> None:
        self.calls.append(("start", name))
        cur = self.containers.get(name)
        if cur is not None:
            self.containers[name] = replace(cur, status="running")

    def stop(self, name: str, *, timeout: int = 10) -> None:
        del timeout
        self.calls.append(("stop", name))
        cur = self.containers.get(name)
        if cur is not None:
            self.containers[name] = replace(cur, status="exited")

    def remove(self, name: str) -> None:
        self.calls.append(("remove", name))
        self.containers.pop(name, None)

    def flush_logs(
        self, unit: str, *, timeout: float, systemctl: str = "/usr/bin/systemctl"
    ) -> None:
        del timeout, systemctl
        self.calls.append(("flush_logs", unit))

    def rename(self, old: str, new: str) -> None:
        self.calls.append(("rename", f"{old}->{new}"))
        if old not in self.containers:
            raise KeyError(old)
        st = self.containers.pop(old)
        self.containers[new] = replace(st, name=new)
        if old in self.created_specs:
            self.created_specs[new] = self.created_specs.pop(old)

    def inspect(self, name: str) -> ContainerState:
        return self.containers.get(name, ContainerState(name=name, exists=False))

    def inspect_raw(self, name: str) -> dict[str, Any]:
        return self.raw_attrs.get(name, {})

    def logs(self, name: str, *, tail: int = 200) -> str:
        raw = self.container_logs.get(name, "")
        return "\n".join(raw.splitlines()[-tail:])

    def pull(self, image: str) -> None:
        self.calls.append(("pull", image))
        self.pulled.append(image)

    def run_release(self, spec: ContainerSpec, *, timeout: float) -> tuple[int | None, str]:
        del spec, timeout
        return 0, "ok"

    def image_tags(self, image_id: str) -> list[str]:
        return self.tags_by_image_id.get(image_id, [])


class RecordingHooks:
    def __init__(self) -> None:
        self.jobs: list[JobSpec] = []
        self.backups: list[BackupTargetSpec] = []
        self.egress: list[EgressRuleSpec] = []
        self.log_archives: list[LogArchiveSpec] = []

    def sync_jobs(self, jobs: Sequence[JobSpec]) -> dict[str, Any]:
        self.jobs = list(jobs)
        return {"count": len(jobs)}

    def sync_backups(self, backups: Sequence[BackupTargetSpec]) -> dict[str, Any]:
        self.backups = list(backups)
        return {"count": len(backups)}

    def sync_egress(self, rules: Sequence[EgressRuleSpec]) -> dict[str, Any]:
        self.egress = list(rules)
        return {"count": len(rules)}

    def sync_log_archives(self, archives: Sequence[LogArchiveSpec]) -> dict[str, Any]:
        self.log_archives = list(archives)
        return {"count": len(archives)}


def _make_config(tmp_path: Path, **overrides: Any) -> BaydConfig:
    base = BaydConfig(
        box_name="eu1",
        env="prod",
        state_dir=tmp_path / "state",
        receipts_dir=tmp_path / "receipts",
        forensics_dir=tmp_path / "forensics",
        env_dir=tmp_path / "env",
        config_dir=tmp_path / "config",
        reconciler_config=ReconcilerConfig(healthcheck_timeout=0.05, healthcheck_poll=0.01),
    )
    return replace(base, **overrides)


def test_config_loads_toml_and_json(tmp_path: Path) -> None:
    toml_path = tmp_path / "bayd.toml"
    toml_path.write_text(
        'box_name = "eu1"\n'
        'env = "staging"\n'
        "listen_port = 9555\n"
        'allowed_tailnet_devices = ["controller-1"]\n'
        "require_signed_manifests = true\n"
        "circuit_breaker_threshold = 5\n",
        encoding="utf-8",
    )
    cfg = load_config(toml_path)
    assert cfg.box_name == "eu1"
    assert cfg.env == "staging"
    assert cfg.listen_port == 9555
    assert cfg.allowed_tailnet_devices == ("controller-1",)
    assert cfg.require_signed_manifests is True
    assert cfg.circuit_breaker_threshold == 5

    json_path = tmp_path / "bayd.json"
    json_path.write_text(
        json.dumps({"box_name": "eu2", "listen_port": 9666, "max_log_lines": 100}),
        encoding="utf-8",
    )
    jcfg = load_config(json_path)
    assert jcfg.box_name == "eu2"
    assert jcfg.listen_port == 9666
    assert jcfg.max_log_lines == 100


def test_reconciler_plan_apply_secrets_hooks_receipt_and_rollback(tmp_path: Path) -> None:
    box_pub, box_priv = generate_box_keypair()
    sign_pub, sign_priv = generate_signing_keypair()

    cfg = _make_config(
        tmp_path,
        signing_public_key_b64=sign_pub,
        require_signed_manifests=True,
        box_private_key_b64=box_priv,
    )
    client = FakeDockerClient()
    state = StateStore(cfg.state_dir)
    telemetry = TelemetryRegistry()
    hooks = RecordingHooks()
    reconciler = HostReconciler(cfg, client, state, telemetry, host_hooks=hooks)

    env_file_path = str(tmp_path / "env" / "webapp.env")
    cfg_file_path = str(tmp_path / "config" / "webapp.conf")

    m1 = compile_box_manifest(
        fleet_name="demo",
        box_name="eu1",
        env="prod",
        fleet_commit="commit-111",
        manifest_id="mf-1",
        projects=[
            {
                "name": "webapp",
                "image": "ghcr.io/example/webapp:1.0.0",
                "domain": "app.example.com",
                "port": 8080,
                "env_path": env_file_path,
                "zero_downtime": True,
                "config_files": [{"path": cfg_file_path, "content": "threads=4\n"}],
                "jobs": [{"name": "clean", "schedule": "daily", "command": "true"}],
                "backups": [{"name": "pg", "kind": "postgres", "container": "pg"}],
                "egress": {"allow_domains": ["api.example.com"]},
                "log_archive": {"bucket": "s3://logs.example.com"},
            }
        ],
        secrets={"webapp": {"API_SECRET": "demo-secret-1"}},
        box_public_key_b64=box_pub,
        signing_private_key_b64=sign_priv,
    )

    # Unsigned manifest is rejected (fail closed)
    unsigned = replace(m1, signature=None)
    with pytest.raises(SignatureVerificationError):
        reconciler.plan(unsigned)

    # Plan does NOT mutate disk or Docker
    plan_res = reconciler.plan(m1)
    assert plan_res["ok"] is True
    assert plan_res["summary"] == {"Create": 1}
    assert not Path(env_file_path).exists()
    assert client.containers == {}

    # Apply decrypts secrets, writes files atomically, creates container, updates Traefik & receipt
    events: list[str] = []
    res1 = reconciler.apply(m1, stream_cb=lambda ev: events.append(str(ev["event"])))
    assert res1["ok"] is True
    assert res1["changed"] is True
    assert "verify" in events and "complete" in events
    assert "webapp" in client.containers
    assert client.created_specs["webapp"].env == {"API_SECRET": "demo-secret-1"}
    assert Path(env_file_path).read_text(encoding="utf-8") == "API_SECRET=demo-secret-1\n"
    assert stat.S_IMODE(Path(env_file_path).stat().st_mode) == 0o600
    assert Path(cfg_file_path).read_text(encoding="utf-8") == "threads=4\n"

    # Hooks executed
    assert len(hooks.jobs) == 1
    assert len(hooks.backups) == 1
    assert len(hooks.egress) == 1
    assert len(hooks.log_archives) == 1

    # Traefik dynamic config updated in memory
    traefik = reconciler.get_traefik_config()
    assert "webapp-router" in traefik["http"]["routers"]

    # v2-compatible receipt written
    receipt_file = Path(res1["receipt_path"])
    assert receipt_file.is_file()
    receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert receipt["receipt_version"] == 1
    assert receipt["result"] == "ok"
    assert receipt["containers"][0]["name"] == "webapp"

    # Apply second manifest (v2 image update) -> CanarySwap, then rollback restores v1
    m2 = compile_box_manifest(
        fleet_name="demo",
        box_name="eu1",
        env="prod",
        fleet_commit="commit-222",
        manifest_id="mf-2",
        projects=[
            {
                "name": "webapp",
                "image": "ghcr.io/example/webapp:2.0.0",
                "domain": "app.example.com",
                "port": 8080,
                "env_path": env_file_path,
                "zero_downtime": True,
            }
        ],
        secrets={"webapp": {"API_SECRET": "demo-secret-2"}},
        box_public_key_b64=box_pub,
        signing_private_key_b64=sign_priv,
    )
    res2 = reconciler.apply(m2)
    assert res2["ok"] is True
    assert res2["plan"] == {"CanarySwap": 1}
    assert client.containers["webapp"].image == "ghcr.io/example/webapp:2.0.0"

    # Rollback cleanly restores m1
    rb = reconciler.rollback()
    assert rb["ok"] is True
    assert rb["rolled_back_to"] == "mf-1"
    assert client.containers["webapp"].image == "ghcr.io/example/webapp:1.0.0"
    assert Path(env_file_path).read_text(encoding="utf-8") == "API_SECRET=demo-secret-1\n"

    # Inspect returns combined status in one call
    inspected = reconciler.inspect("prod")
    assert inspected["bayd_version"] == "3.0.0"
    assert inspected["receipt"]["result"] == "ok"
    assert "webapp" in inspected["containers"]


def test_adopt_v2_zero_restart_and_diff_reporting(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    client = FakeDockerClient()
    state = StateStore(cfg.state_dir)
    telemetry = TelemetryRegistry()
    reconciler = HostReconciler(cfg, client, state, telemetry)

    manifest = compile_box_manifest(
        fleet_name="demo",
        box_name="eu1",
        env="prod",
        manifest_id="mf-adopt",
        projects=[
            {"name": "adopted-svc", "image": "ghcr.io/example/adopted:1.0"},
            {"name": "drifted-svc", "image": "ghcr.io/example/drifted:2.0"},
        ],
    )
    adopted_spec = next(c for c in manifest.containers if c.name == "adopted-svc")
    # Simulate existing v2 running containers
    client.containers["adopted-svc"] = ContainerState(
        name="adopted-svc",
        exists=True,
        image=adopted_spec.image,
        config_hash=adopted_spec.config_hash,
        status="running",
        health="healthy",
        managed=True,
        image_id=f"sha256:{'b' * 64}",
        local_image_id=f"sha256:{'b' * 64}",
    )
    client.containers["drifted-svc"] = ContainerState(
        name="drifted-svc",
        exists=True,
        image="ghcr.io/example/drifted:1.0",
        config_hash="old-v2-hash",
        status="running",
        health="healthy",
        managed=True,
    )
    client.containers["legacy-orphan"] = ContainerState(
        name="legacy-orphan",
        exists=True,
        image="ghcr.io/example/orphan:1.0",
        config_hash="orphan-hash",
        status="running",
        managed=True,
    )

    report = reconciler.adopt_v2(manifest)
    assert report["ok"] is True
    assert report["all_zero_restart"] is False
    assert report["zero_restart_adopted"] == ["adopted-svc"]
    assert len(report["would_recreate"]) == 1
    assert report["would_recreate"][0]["name"] == "drifted-svc"
    assert any("image:" in r for r in report["would_recreate"][0]["reasons"])
    assert report["unmanaged_or_orphaned"] == ["legacy-orphan"]
    # Verify non-destructive: no Docker mutations occurred
    assert client.calls == []

    # When all containers match config_hash, all_zero_restart is True
    drifted_spec = next(c for c in manifest.containers if c.name == "drifted-svc")
    client.containers["drifted-svc"] = ContainerState(
        name="drifted-svc",
        exists=True,
        image=drifted_spec.image,
        config_hash=drifted_spec.config_hash,
        status="running",
        health="healthy",
        managed=True,
    )
    clean_report = reconciler.adopt_v2(manifest)
    assert clean_report["all_zero_restart"] is True
    assert clean_report["zero_restart_adopted"] == ["adopted-svc", "drifted-svc"]
    assert clean_report["would_recreate"] == []


def test_crash_forensics_capture_scrubbing_policy_and_prometheus(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    client = FakeDockerClient()
    client.fail_on_create.add("crashy")
    state = StateStore(cfg.state_dir)
    telemetry = TelemetryRegistry()
    reconciler = HostReconciler(cfg, client, state, telemetry)

    manifest = compile_box_manifest(
        fleet_name="demo",
        box_name="eu1",
        env="prod",
        fleet_commit="badcommit123",
        manifest_id="mf-crash",
        projects=[{"name": "crashy", "image": "ghcr.io/example/crashy:1.0"}],
    )

    result = reconciler.apply(manifest)
    assert result["ok"] is False
    assert len(result["forensics"]) == 1
    bundle_dict = result["forensics"][0]
    assert bundle_dict["container_name"] == "crashy"
    assert bundle_dict["exit_code"] == 137
    assert bundle_dict["oom_killed"] is True
    # Secrets and email scrubbed from forensic log tail!
    assert "super-secret-value" not in bundle_dict["log_tail"]
    assert "alice@example.com" not in bundle_dict["log_tail"]
    assert "[REDACTED]" in bundle_dict["log_tail"]

    # Persisted on disk and readable via list/load
    listed = list_forensics(cfg.forensics_dir)
    assert len(listed) == 1
    loaded = load_forensic(cfg.forensics_dir, bundle_dict["bundle_id"])
    assert loaded is not None
    assert loaded.oom_killed is True

    # Path traversal rejected
    with pytest.raises(ValueError, match="invalid forensic bundle id"):
        load_forensic(cfg.forensics_dir, "../escape")

    # Auto-rollback policy helper
    policy = PolicySpec(max_auto_blast_radius=2, allow_agent_rollback=True)
    allow, reason = should_auto_rollback(
        policy, failed_count=1, total_changes=1, forensic_bundles=[loaded]
    )
    assert allow is True
    assert "OOMKilled" in reason

    deny_blast, blast_reason = should_auto_rollback(
        policy, failed_count=1, total_changes=5, forensic_bundles=[loaded]
    )
    assert deny_blast is False
    assert "blast radius" in blast_reason

    deny_disabled, _ = should_auto_rollback(
        PolicySpec(allow_agent_rollback=False), failed_count=1, total_changes=1
    )
    assert deny_disabled is False

    # Standalone capture_forensics + scrub_logs
    scrubbed = scrub_logs("Authorization: Bearer demo-tok-123\nAPI_KEY=demo-key-456\n")
    assert "demo-tok-123" not in scrubbed
    assert "demo-key-456" not in scrubbed

    direct = capture_forensics(client, "crashy", "manual check", "abc")
    assert direct.container_name == "crashy"

    # Prometheus exposition format + dead-man's-switch heartbeat
    telemetry.record_backup("pg-main", timestamp=1700000000.0)
    prom = telemetry.render_prometheus()
    assert 'bayd_deploys_total{result="failed"} 1' in prom
    assert "bayd_reconcile_duration_seconds_bucket" in prom
    assert "bayd_forensic_bundles_total 1" in prom
    assert 'bayd_backup_last_success_timestamp_seconds{target="pg-main"}' in prom

    heartbeat = telemetry.dead_mans_switch_payload(box_name="eu1", env="prod")
    assert heartbeat["box"] == "eu1"
    assert heartbeat["forensic_bundles_total"] == 1
    assert "pg-main" in heartbeat["backup_age_seconds"]


def test_sign_manifest_roundtrip_on_reconciler_plan(tmp_path: Path) -> None:
    pub, priv = generate_signing_keypair()
    cfg = _make_config(tmp_path, signing_public_key_b64=pub, require_signed_manifests=True)
    reconciler = HostReconciler(
        cfg, FakeDockerClient(), StateStore(cfg.state_dir), TelemetryRegistry()
    )
    manifest = sign_manifest(
        HostManifest(manifest_id="mf-empty", box_name="eu1"), priv, key_id="k1"
    )
    out = reconciler.plan(manifest)
    assert out["ok"] is True
    assert out["is_noop"] is True
    # The fallback key does not prove the claimed name "k1", so it is not reported.
    assert out["verified_signer"] == "default"


def test_config_loads_authorized_signers_from_toml_and_json(tmp_path: Path) -> None:
    alice_pub, _ = generate_signing_keypair()
    bob_pub, _ = generate_signing_keypair()

    toml_path = tmp_path / "bayd-signers.toml"
    toml_path.write_text(
        'box_name = "eu1"\n'
        "require_signed_manifests = true\n"
        "\n"
        "[auth.authorized_signers]\n"
        f'"alice-laptop" = "{alice_pub}"\n'
        f'"bob-ci" = "{bob_pub}"\n',
        encoding="utf-8",
    )
    tcfg = load_config(toml_path)
    assert tcfg.authorized_signers == {"alice-laptop": alice_pub, "bob-ci": bob_pub}

    json_nested = tmp_path / "bayd-nested.json"
    json_nested.write_text(
        json.dumps({"box_name": "eu1", "auth": {"authorized_signers": {"alice": alice_pub}}}),
        encoding="utf-8",
    )
    assert load_config(json_nested).authorized_signers == {"alice": alice_pub}

    json_top = tmp_path / "bayd-top.json"
    json_top.write_text(
        json.dumps({"box_name": "eu1", "authorized_signers": {"bob": bob_pub}}),
        encoding="utf-8",
    )
    assert load_config(json_top).authorized_signers == {"bob": bob_pub}


def test_reconciler_multisigner_audit_revocation_and_legacy_compat(tmp_path: Path) -> None:
    alice_pub, alice_priv = generate_signing_keypair()
    bob_pub, bob_priv = generate_signing_keypair()
    legacy_pub, legacy_priv = generate_signing_keypair()

    cfg = _make_config(
        tmp_path,
        authorized_signers={"alice": alice_pub, "bob": bob_pub},
        signing_public_key_b64=legacy_pub,
        require_signed_manifests=True,
    )
    client = FakeDockerClient()
    state = StateStore(cfg.state_dir)
    telemetry = TelemetryRegistry()
    reconciler = HostReconciler(cfg, client, state, telemetry)

    base = HostManifest(manifest_id="mf-multi-1", box_name="eu1")
    alice_mf = sign_manifest(base, alice_priv, key_id="alice")
    bob_mf = sign_manifest(replace(base, manifest_id="mf-multi-2"), bob_priv, key_id="bob")
    legacy_mf = sign_manifest(replace(base, manifest_id="mf-legacy"), legacy_priv, key_id="")

    # Plan and apply record verified_signer in responses and persisted history
    plan_alice = reconciler.plan(alice_mf)
    assert plan_alice["verified_signer"] == "alice"
    apply_alice = reconciler.apply(alice_mf)
    assert apply_alice["verified_signer"] == "alice"

    apply_bob = reconciler.apply(bob_mf)
    assert apply_bob["verified_signer"] == "bob"

    apply_legacy = reconciler.apply(legacy_mf)
    assert apply_legacy["verified_signer"] == "default"

    history = state.load().applied_history
    assert [entry["verified_signer"] for entry in history[-3:]] == ["alice", "bob", "default"]

    # Revoking bob rejects bob-signed manifests while keeping alice valid
    revoked_cfg = replace(cfg, authorized_signers={"alice": alice_pub})
    reconciler_revoked = HostReconciler(revoked_cfg, client, state, telemetry)
    with pytest.raises(ManifestVerificationError):
        reconciler_revoked.plan(bob_mf)
    with pytest.raises(SignatureVerificationError):
        reconciler_revoked.apply(bob_mf)
    assert reconciler_revoked.plan(alice_mf)["verified_signer"] == "alice"

    # Optional signing mode: unsigned passes, valid signature verifies, invalid signature fails
    opt_cfg = replace(revoked_cfg, require_signed_manifests=False)
    opt_reconciler = HostReconciler(opt_cfg, client, state, telemetry)
    assert opt_reconciler.plan(base)["verified_signer"] == ""
    assert opt_reconciler.plan(alice_mf)["verified_signer"] == "alice"
    with pytest.raises(ManifestVerificationError):
        opt_reconciler.plan(bob_mf)

    # Required signing with zero keys configured fails closed
    no_key_cfg = _make_config(tmp_path / "nokey", require_signed_manifests=True)
    no_key_rec = HostReconciler(
        no_key_cfg, FakeDockerClient(), StateStore(no_key_cfg.state_dir), TelemetryRegistry()
    )
    with pytest.raises(ManifestVerificationError):
        no_key_rec.plan(alice_mf)
