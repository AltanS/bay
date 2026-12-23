"""Unit and live-loopback tests for Bay v3 client, control plane, keys, ACLs, and CLI."""
from __future__ import annotations

import json
import stat
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import typer
from typer.testing import CliRunner

from bay_cli.commands import v3_cmd
from bay_cli.errors import BayError
from bay_cli.v3_client import (
    AutoFallbackClient,
    BaydClient,
    BaydClientError,
    SshBridgeClient,
    manifest_to_reconcile_bundle,
    parse_prometheus_metrics,
)
from bay_cli.v3_control import (
    KEYS_PRIVATE_DIR,
    KEYS_PUBLIC_FILE,
    add_signer_key,
    audit_fleet_acl,
    compile_fleet_acl,
    compile_fleet_manifests,
    create_approval_record,
    direct_forensics,
    direct_logs,
    direct_plan,
    direct_rollback,
    direct_status,
    direct_up,
    init_v3_keys,
    list_signer_keys,
    load_local_signing_key,
    revoke_signer_key,
    rotate_box_secret,
    verify_approval,
)
from bay_reconcile.bundle import load_bundle
from bay_reconcile.models import ContainerSpec, ContainerState, ReconcilerConfig
from bay_spec import (
    PolicySpec,
    compile_box_manifest,
    decrypt_secrets_for_box,
    generate_signing_keypair,
    verify_manifest,
    verify_manifest_any,
)
from bayd import BaydConfig, create_server


class LoopbackFakeDocker:
    """In-memory DockerClient implementation for live BaydHTTPServer loopback tests."""

    def __init__(self) -> None:
        self.containers: dict[str, ContainerState] = {}
        self.created_specs: dict[str, ContainerSpec] = {}
        self.raw_attrs: dict[str, dict[str, Any]] = {}
        self.container_logs: dict[str, str] = {}
        self.fail_on_create: set[str] = set()
        self.calls: list[tuple[str, str]] = []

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
                restart_count=1,
            )
            self.raw_attrs[name] = {"State": {"ExitCode": 137, "OOMKilled": True}}
            self.container_logs[name] = (
                "booting service\n"
                "API_TOKEN=demo-secret-val\n"
                "OOM crash for user ops@example.com\n"
            )
            raise RuntimeError(f"container {name} crashed on startup")
        self.created_specs[name] = spec
        self.containers[name] = ContainerState(
            name=name,
            exists=True,
            image=spec.image,
            config_hash=spec.config_hash,
            status="running",
            health="healthy",
            managed=True,
            restart_count=0,
            image_id=f"sha256:{'1' * 64}",
            local_image_id=f"sha256:{'1' * 64}",
            env=dict(spec.env),
            labels=dict(spec.labels),
        )
        self.container_logs.setdefault(
            name,
            f"started {name}\nSECRET_KEY=top-secret-demo\nlistening on :8080\n",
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

    def rename(self, old: str, new: str) -> None:
        self.calls.append(("rename", f"{old}->{new}"))
        st = self.containers.pop(old)
        self.containers[new] = replace(st, name=new)
        if old in self.created_specs:
            self.created_specs[new] = self.created_specs.pop(old)

    def flush_logs(
        self, unit: str, *, timeout: float, systemctl: str = "/usr/bin/systemctl"
    ) -> None:
        del unit, timeout, systemctl

    def inspect(self, name: str) -> ContainerState:
        return self.containers.get(name, ContainerState(name=name, exists=False))

    def inspect_raw(self, name: str) -> dict[str, Any]:
        return self.raw_attrs.get(name, {})

    def logs(self, name: str, *, tail: int = 200) -> str:
        lines = self.container_logs.get(name, "").splitlines()
        return "\n".join(lines[-tail:])

    def pull(self, image: str) -> None:
        self.calls.append(("pull", image))

    def run_once(
        self,
        spec: ContainerSpec,
        command: str | list[str] | tuple[str, ...],
        *,
        name: str,
        timeout: float,
    ) -> tuple[int, str]:
        del spec, command, name, timeout
        return 0, "ok"

    def image_id(self, image: str) -> str | None:
        del image
        return f"sha256:{'1' * 64}"

    def image_tags(self, image_id: str) -> list[str]:
        del image_id
        return []


@contextmanager
def running_bayd(
    tmp_path: Path,
    *,
    box_name: str = "eu1",
    env: str = "prod",
    signing_public_key_b64: str | None = None,
    authorized_signers: dict[str, str] | None = None,
    require_signed_manifests: bool = False,
    box_private_key_b64: str | None = None,
    bearer_token: str | None = "test-bearer-token",
    allowed_tailnet_devices: tuple[str, ...] = ("laptop.tailnet.internal",),
    docker: LoopbackFakeDocker | None = None,
) -> Iterator[tuple[str, LoopbackFakeDocker, Any]]:
    fake_docker = docker or LoopbackFakeDocker()
    base_dir = tmp_path / f"bayd-{box_name}"
    cfg = BaydConfig(
        listen_host="127.0.0.1",
        listen_port=0,
        box_name=box_name,
        env=env,
        state_dir=base_dir / "state",
        receipts_dir=base_dir / "receipts",
        forensics_dir=base_dir / "forensics",
        env_dir=base_dir / "env",
        config_dir=base_dir / "config",
        signing_public_key_b64=signing_public_key_b64,
        authorized_signers=dict(authorized_signers or {}),
        require_signed_manifests=require_signed_manifests,
        box_private_key_b64=box_private_key_b64,
        bearer_token=bearer_token,
        allowed_tailnet_devices=allowed_tailnet_devices,
        reconciler_config=ReconcilerConfig(healthcheck_timeout=0.05, healthcheck_poll=0.01),
    )
    server = create_server(cfg, docker_client=fake_docker)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", fake_docker, server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _write_ha_fleet(
    fleet_dir: Path,
    *,
    boxes_extra: dict[str, str] | None = None,
    include_pitr: bool = True,
) -> None:
    fleet_dir.mkdir(parents=True, exist_ok=True)
    eu1_extra = (boxes_extra or {}).get("eu1", "")
    eu2_extra = (boxes_extra or {}).get("eu2", "")
    pitr_block = ""
    if include_pitr:
        pitr_block = """
[resources.postgres]
kind = "postgres"
box = "eu1"
image = "postgres:16-alpine"
port = 5432

[resources.postgres.backup]
method = "pg_dump"
databases = ["webapp"]
schedule = "0 3 * * *"
pitr_wal_enabled = true
wal_archive_bucket = "s3://example-wal-archive/prod"
restore_test_schedule = "0 5 * * 0"
"""
    (fleet_dir / "bay.fleet.toml").write_text(
        f"""
name = "demo-fleet"
format = 2
default_box = "eu1"
default_domain = "example.com"

[boxes.eu1]
env = "prod"
tailnet_ip = "100.64.0.11"
{eu1_extra}

[boxes.eu2]
env = "prod"
tailnet_ip = "100.64.0.12"
{eu2_extra}
{pitr_block}
""",
        encoding="utf-8",
    )

    proj_dir = fleet_dir / "projects" / "webapp"
    proj_dir.mkdir(parents=True, exist_ok=True)
    (proj_dir / "bay.toml").write_text(
        """
name = "webapp"
fleet = "demo-fleet"
image = "ghcr.io/example/webapp:v1"
port = 8080
replicas = 2
health = "/healthz"
zero_downtime = true

[access]
mode = "public"

[env]
APP_MODE = "prod"

[deploy.prod]
boxes = ["eu1", "eu2"]
domain = "app.example.com"
""",
        encoding="utf-8",
    )


def test_bayd_client_full_endpoints_and_ndjson_streaming(tmp_path: Path) -> None:
    with running_bayd(tmp_path, box_name="eu1") as (base_url, docker, _server):
        # Unauthenticated request fails closed (401)
        unauth = BaydClient(base_url, box_name="eu1")
        with pytest.raises(BaydClientError) as exc_info:
            unauth.status()
        assert exc_info.value.status_code == 401

        # Authenticated with Tailnet device header
        client = BaydClient(
            base_url,
            box_name="eu1",
            tailnet_device="laptop.tailnet.internal",
        )
        health = client.health()
        assert health["ok"] is True
        assert health["box"] == "eu1"

        manifest_v1 = compile_box_manifest(
            fleet_name="demo",
            box_name="eu1",
            env="prod",
            manifest_id="mf-v1",
            projects=[
                {
                    "name": "api",
                    "image": "ghcr.io/example/api:v1",
                    "domain": "api.example.com",
                    "port": 8080,
                }
            ],
        )

        # Plan
        planned = client.plan(manifest_v1)
        assert planned["ok"] is True
        assert planned["summary"]["Create"] == 1

        # Streaming NDJSON apply
        events: list[dict[str, Any]] = []
        applied = client.apply(manifest_v1, stream_cb=events.append)
        assert applied["ok"] is True
        assert applied["changed"] is True
        event_names = [e["event"] for e in events]
        assert "verify" in event_names
        assert "execute" in event_names
        assert "result" in event_names

        # Zero-restart adoption check
        adopted = client.adopt(manifest_v1)
        assert adopted["ok"] is True
        assert adopted["all_zero_restart"] is True
        assert "api" in adopted["zero_restart_adopted"]

        # Logs with scrubbing
        logs_res = client.logs("api", tail=50, scrub=True)
        assert logs_res["ok"] is True
        assert "[REDACTED]" in logs_res["logs"]
        assert "top-secret-demo" not in logs_res["logs"]

        # Metrics
        raw_metrics = client.metrics()
        assert "bayd_deploys_total" in raw_metrics
        parsed_metrics = parse_prometheus_metrics(raw_metrics)
        assert parsed_metrics

        # Apply v2 then rollback to v1
        manifest_v2 = compile_box_manifest(
            fleet_name="demo",
            box_name="eu1",
            env="prod",
            manifest_id="mf-v2",
            projects=[
                {
                    "name": "api",
                    "image": "ghcr.io/example/api:v2",
                    "domain": "api.example.com",
                    "port": 8080,
                }
            ],
        )
        client.apply(manifest_v2)
        rb = client.rollback()
        assert rb["ok"] is True
        assert rb["rolled_back_to"] == "mf-v1"

        # Trigger crash forensics and retrieve via client
        docker.fail_on_create.add("broken")
        manifest_fail = compile_box_manifest(
            fleet_name="demo",
            box_name="eu1",
            env="prod",
            manifest_id="mf-fail",
            projects=[{"name": "broken", "image": "ghcr.io/example/broken:v1", "port": 8080}],
        )
        fail_res = client.apply(manifest_fail)
        assert fail_res["ok"] is False
        assert len(fail_res["forensics"]) == 1
        bid = fail_res["forensics"][0]["bundle_id"]

        listed = client.list_forensics()
        assert listed["ok"] is True
        assert any(item["bundle_id"] == bid for item in listed["forensics"])

        fetched = client.get_forensic(bid)
        assert fetched["ok"] is True
        assert fetched["forensic"]["oom_killed"] is True
        assert "[REDACTED]" in fetched["forensic"]["log_tail"]
        assert "[REDACTED_EMAIL]" in fetched["forensic"]["log_tail"]


def test_ssh_bridge_multiplexed_argv_bundle_and_autofallback(tmp_path: Path) -> None:
    manifest = compile_box_manifest(
        fleet_name="demo",
        box_name="eu1",
        env="prod",
        manifest_id="mf-ssh-1",
        projects=[
            {
                "name": "svc",
                "image": "ghcr.io/example/svc:v1",
                "port": 8080,
                "cpus": 1.5,
                "shm_size": "256m",
                "env": {"APP_ENV": "prod"},
            }
        ],
    )
    bundle = manifest_to_reconcile_bundle(manifest, remove_orphans=True)
    # Bundle must load cleanly with bay_reconcile.bundle.load_bundle
    loaded = load_bundle(bundle)
    assert loaded.stack == "demo"
    assert loaded.remove_orphans is True
    assert len(loaded.containers) == 1
    assert loaded.containers[0].nano_cpus == 1_500_000_000
    assert loaded.containers[0].shm_size == 256 * 1024 * 1024

    captured_calls: list[tuple[list[str], str]] = []

    def fake_runner(
        argv: list[str],
        *,
        input: str = "",
        text: bool = True,
        capture_output: bool = True,
        timeout: float = 120.0,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del text, capture_output, timeout, check
        captured_calls.append((argv, input))
        if "--plan-only" in argv[-1]:
            # What `python3 -m bay_reconcile --plan-only` prints.
            described = [{"name": "svc", "action": "create", "reasons": []}]
            out = json.dumps({"ok": True, "plan": {"create": 1}, "containers": described})
        else:
            out = json.dumps({"ok": True, "changed": True, "plan": {"create": 1}, "results": []})
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    ssh_client = SshBridgeClient(
        host="192.0.2.10",
        box_name="eu1",
        user="deploy",
        port=2222,
        control_path=str(tmp_path / "cm.sock"),
        runner=fake_runner,
    )
    plan_res = ssh_client.plan(manifest)
    assert plan_res["ok"] is True
    assert plan_res["transport"] == "ssh-bridge"
    argv_plan, stdin_plan = captured_calls[0]
    assert "ControlMaster=auto" in argv_plan
    assert f"ControlPath={tmp_path / 'cm.sock'}" in argv_plan
    assert "deploy@192.0.2.10" in argv_plan
    assert "bay_reconcile" in argv_plan[-1]
    assert json.loads(stdin_plan)["manifest_id"] == "mf-ssh-1"

    # AutoFallbackClient falls back to SSH when bayd port refuses connection
    dead_bayd = BaydClient("http://127.0.0.1:1", box_name="eu1", timeout=0.5)
    auto = AutoFallbackClient(dead_bayd, ssh_client)
    events: list[dict[str, Any]] = []
    apply_res = auto.apply(manifest, stream_cb=events.append)
    assert apply_res["ok"] is True
    assert apply_res["transport"] == "ssh-bridge"
    assert any(e["event"] == "ssh_bridge_start" for e in events)


def test_init_v3_keys_permissions_and_rotation(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    _write_ha_fleet(fleet_dir)

    res = init_v3_keys(fleet_dir)
    assert res["ok"] is True
    assert res["boxes"] == ["eu1", "eu2"]
    assert res["gitignore_updated"] is True

    priv_dir = fleet_dir / KEYS_PRIVATE_DIR
    assert stat.S_IMODE(priv_dir.stat().st_mode) == 0o700
    for key_file in (priv_dir / "signing.key", priv_dir / "box-eu1.key", priv_dir / "box-eu2.key"):
        assert key_file.is_file()
        assert stat.S_IMODE(key_file.stat().st_mode) == 0o600

    gitignore_text = (fleet_dir / ".gitignore").read_text(encoding="utf-8")
    assert ".bay-keys/" in gitignore_text

    # Public keys file must never contain private keys
    pub_doc = json.loads((fleet_dir / KEYS_PUBLIC_FILE).read_text(encoding="utf-8"))
    priv_eu1 = (priv_dir / "box-eu1.key").read_text(encoding="utf-8").strip()
    assert priv_eu1 not in json.dumps(pub_doc)
    assert pub_doc["boxes"]["eu1"]["public_key_b64"]

    # Rotate box X25519 keypair and reseal secrets
    rot_box = rotate_box_secret(
        fleet_dir,
        "eu1",
        secrets_to_reseal={"DB_PASS": "new-pass-123"},
    )
    assert rot_box["ok"] is True
    assert rot_box["mode"] == "box_keypair"
    new_priv_eu1 = (priv_dir / "box-eu1.key").read_text(encoding="utf-8").strip()
    assert new_priv_eu1 != priv_eu1
    decrypted = decrypt_secrets_for_box(rot_box["resealed_envelope"], new_priv_eu1, "eu1")
    assert decrypted == {"DB_PASS": "new-pass-123"}

    # Named dual-window secret rotation
    rot_secret = rotate_box_secret(
        fleet_dir,
        "eu1",
        secret_name="WEBHOOK_TOKEN",
        current_value="old-token",
        new_value="next-token",
        window_seconds=1800,
    )
    assert rot_secret["ok"] is True
    assert rot_secret["has_previous"] is True
    unwrapped = decrypt_secrets_for_box(rot_secret["sealed_envelope"], new_priv_eu1, "eu1")
    assert unwrapped["WEBHOOK_TOKEN"] == "next-token"
    assert unwrapped["WEBHOOK_TOKEN_PREVIOUS"] == "old-token"


def test_direct_plan_up_status_signed_sealed_and_policy_gate(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    _write_ha_fleet(fleet_dir)
    keys_res = init_v3_keys(fleet_dir)

    priv_dir = fleet_dir / KEYS_PRIVATE_DIR
    eu1_priv = (priv_dir / "box-eu1.key").read_text(encoding="utf-8").strip()
    eu2_priv = (priv_dir / "box-eu2.key").read_text(encoding="utf-8").strip()
    sign_priv = (priv_dir / "signing.key").read_text(encoding="utf-8").strip()
    sign_pub = keys_res["signing_public_key_b64"]

    # Verify HA multi-box, replicas=2, PITR WAL, Ed25519 signature, and X25519 sealing
    manifests = compile_fleet_manifests(
        fleet_dir,
        "prod",
        secrets={"webapp": {"SESSION_SECRET": "sealed-session-secret"}},
    )
    assert set(manifests) == {"eu1", "eu2"}
    assert verify_manifest(manifests["eu1"], sign_pub) is True
    assert verify_manifest(manifests["eu2"], sign_pub) is True
    # Multi-box HA + 2 local replicas -> 2 local backends + 1 peer backend = 3 backends
    assert len(manifests["eu1"].traefik_routes[0].backends) == 3
    assert any(b.pitr_wal_enabled for b in manifests["eu1"].backups)
    # Secrets are sealed per box and absent from plaintext
    eu1_env = next(e for e in manifests["eu1"].env_files if e.service == "webapp")
    assert eu1_env.plaintext == {}
    assert eu1_env.encrypted_box_payload is not None
    decrypted_eu1 = decrypt_secrets_for_box(eu1_env.encrypted_box_payload, eu1_priv, "eu1")
    assert decrypted_eu1["SESSION_SECRET"] == "sealed-session-secret"

    # v3 containers have no Traefik labels, so `direct_up` refuses to create a routed
    # app (tests/test_v3_control_audit_p1.py). The apply below uses an internal one.
    app_toml = fleet_dir / "projects" / "webapp" / "bay.toml"
    app_toml.write_text(
        app_toml.read_text(encoding="utf-8").replace('mode = "public"', 'mode = "internal"'),
        encoding="utf-8",
    )

    with (
        running_bayd(
            tmp_path,
            box_name="eu1",
            signing_public_key_b64=sign_pub,
            require_signed_manifests=True,
            box_private_key_b64=eu1_priv,
            bearer_token="tok-eu1",
        ) as (url1, docker1, _srv1),
        running_bayd(
            tmp_path,
            box_name="eu2",
            signing_public_key_b64=sign_pub,
            require_signed_manifests=True,
            box_private_key_b64=eu2_priv,
            bearer_token="tok-eu2",
        ) as (url2, docker2, _srv2),
    ):
        clients = {
            "eu1": BaydClient(url1, box_name="eu1", bearer_token="tok-eu1"),
            "eu2": BaydClient(url2, box_name="eu2", bearer_token="tok-eu2"),
        }

        # Blast radius 2 -> initial 5-container deploy requires human approval
        strict_policy = PolicySpec(
            auto_allowed_risks=("low",),
            require_human_approval=("high", "critical"),
            max_auto_blast_radius=2,
        )
        plan_res = direct_plan(
            fleet_dir,
            "prod",
            secrets={"webapp": {"SESSION_SECRET": "sealed-session-secret"}},
            policy=strict_policy,
            box_clients=clients,
        )
        assert plan_res["ok"] is True
        assert plan_res["policy_evaluation"]["requires_human_approval"] is True
        assert plan_res["next_actions"][0]["argv"][:4] == ["bay", "v3", "up", "prod"]
        assert "--approval-token" in plan_res["next_actions"][0]["argv"]

        # direct_up without approval MUST be refused fail-closed
        refused = direct_up(
            fleet_dir,
            "prod",
            secrets={"webapp": {"SESSION_SECRET": "sealed-session-secret"}},
            policy=strict_policy,
            box_clients=clients,
        )
        assert refused["ok"] is False
        assert refused["policy_refused"] is True
        assert docker1.containers == {}
        assert docker2.containers == {}

        # Plain digest token is refused when fleet signing key requires Ed25519 signature
        refused_unsigned = direct_up(
            fleet_dir,
            "prod",
            secrets={"webapp": {"SESSION_SECRET": "sealed-session-secret"}},
            policy=strict_policy,
            approval_token=plan_res["policy_evaluation"]["approval_digest"],
            box_clients=clients,
        )
        assert refused_unsigned["ok"] is False
        assert refused_unsigned["policy_refused"] is True

        # Create Ed25519-signed approval record bound to exact plan digest
        approval_rec = create_approval_record(
            plan_res,
            private_key_b64=sign_priv,
            approver="sre@example.com",
            signer_key_id=keys_res["signing_key_id"],
        )
        ok_ver, _ = verify_approval(
            plan_res["policy_evaluation"]["approval_digest"],
            approval_record=approval_rec,
            signing_public_key_b64=sign_pub,
        )
        assert ok_ver is True

        streamed: list[dict[str, Any]] = []
        up_res = direct_up(
            fleet_dir,
            "prod",
            secrets={"webapp": {"SESSION_SECRET": "sealed-session-secret"}},
            policy=strict_policy,
            approval_record=approval_rec,
            stream_cb=streamed.append,
            box_clients=clients,
        )
        assert up_res["ok"] is True
        assert up_res["changed"] is True
        assert set(up_res["receipts"]) == {"eu1", "eu2"}
        assert {ev["box"] for ev in streamed} == {"eu1", "eu2"}
        # Decrypted secrets were delivered to both boxes' containers
        assert docker1.containers["webapp-1"].env["SESSION_SECRET"] == "sealed-session-secret"
        assert docker2.containers["webapp-2"].env["SESSION_SECRET"] == "sealed-session-secret"

        # direct_status aggregates both boxes and Prometheus metrics
        st = direct_status(fleet_dir, "prod", box_clients=clients)
        assert st["ok"] is True
        assert st["summary"]["boxes_healthy"] == 2
        assert st["summary"]["containers_running"] == 5

        # direct_logs fetches scrubbed logs across boxes
        logs_res = direct_logs(fleet_dir, "prod", "webapp-1", box_clients=clients)
        assert logs_res["ok"] is True
        assert "[REDACTED]" in logs_res["boxes"]["eu1"]["logs"]

        # Trigger failure on eu2 to verify immediate ForensicBundle surfacing
        docker2.fail_on_create.add("crasher")
        fail_up = direct_up(
            fleet_dir,
            "prod",
            box="eu2",
            extra_projects=[
                {
                    "name": "crasher",
                    "image": "ghcr.io/example/crasher:v1",
                    "boxes": ["eu2"],
                    "port": 8080,
                }
            ],
            policy=PolicySpec(max_auto_blast_radius=10),
            box_clients=clients,
        )
        assert fail_up["ok"] is False
        assert len(fail_up["forensics"]) == 1
        assert fail_up["forensics"][0]["box"] == "eu2"
        assert any(a["id"] == "rollback" for a in fail_up["next_actions"])

        # direct_forensics lists & fetches the bundle
        f_list = direct_forensics(fleet_dir, "prod", box="eu2", box_clients=clients)
        assert f_list["ok"] is True
        bid = f_list["forensics"][0]["bundle_id"]
        f_one = direct_forensics(fleet_dir, "prod", box="eu2", bundle_id=bid, box_clients=clients)
        assert f_one["ok"] is True
        assert f_one["forensic"]["container_name"] == "crasher"

        # direct_rollback restores eu2
        rb = direct_rollback(fleet_dir, "prod", box="eu2", box_clients=clients)
        assert rb["ok"] is True


def test_compile_and_audit_fleet_acl(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    _write_ha_fleet(fleet_dir)
    (fleet_dir / "bay.acl.toml").write_text(
        """
[[operators]]
user = "admin@example.com"
role = "admin"
""",
        encoding="utf-8",
    )

    compiled = compile_fleet_acl(fleet_dir)
    assert compiled["ok"] is True
    assert compiled["findings"] == []
    assert compiled["policy"]["hosts"]["eu1"] == "100.64.0.11"
    assert compiled["policy"]["hosts"]["eu2"] == "100.64.0.12"
    assert ["eu1", "eu2"] in compiled["expected_peers"]

    # Half-listed policy (eu1 -> eu2 without eu2 -> eu1) must be caught
    broken_policy = {
        "hosts": {"eu1": "100.64.0.11", "eu2": "100.64.0.12"},
        "groups": {},
        "tagOwners": {},
        "acls": [{"action": "accept", "src": ["eu1"], "dst": ["eu2:443"]}],
    }
    audited = audit_fleet_acl(fleet_dir, policy=broken_policy)
    assert audited["ok"] is False
    kinds = {f["kind"] for f in audited["findings"]}
    assert "missing_reverse_rule" in kinds


def test_v3_cli_commands_and_fast_import(tmp_path: Path) -> None:
    # Verify importing v3_cmd does not pull requests or ruamel.yaml
    code = (
        "import bay_cli.commands.v3_cmd, sys; "
        "leaked = [m for m in ('requests', 'ruamel.yaml') if m in sys.modules]; "
        "print(','.join(leaked))"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert proc.stdout.strip() == ""

    fleet_dir = tmp_path / "fleet"
    _write_ha_fleet(fleet_dir)

    runner = CliRunner()
    root_app = typer.Typer()
    root_app.add_typer(v3_cmd.v3_app, name="v3")

    # bay v3 keys init --json
    res_keys = runner.invoke(root_app, ["v3", "keys", "init", "--fleet", str(fleet_dir), "--json"])
    assert res_keys.exit_code == 0, res_keys.output
    parsed_keys = json.loads(res_keys.stdout)
    assert parsed_keys["ok"] is True
    assert parsed_keys["boxes"] == ["eu1", "eu2"]

    # bay v3 acl compile --json
    out_acl = tmp_path / "acl.hujson"
    res_acl = runner.invoke(
        root_app,
        ["v3", "acl", "compile", "--fleet", str(fleet_dir), "--out", str(out_acl), "--json"],
    )
    assert res_acl.exit_code == 0, res_acl.output
    assert out_acl.is_file()
    assert json.loads(res_acl.stdout)["ok"] is True

    # bay v3 acl audit --json
    res_audit = runner.invoke(root_app, ["v3", "acl", "audit", "--fleet", str(fleet_dir), "--json"])
    assert res_audit.exit_code == 0, res_audit.output
    assert json.loads(res_audit.stdout)["ok"] is True


def test_multisigner_keys_lifecycle_cli_and_live_revocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet_dir = tmp_path / "fleet"
    _write_ha_fleet(fleet_dir)
    init_res = init_v3_keys(fleet_dir)
    legacy_pub = init_res["signing_public_key_b64"]

    # 1. Generate per-operator key for alice -> 0600 private key + .gitignore + authorized_signers
    alice_res = add_signer_key(fleet_dir, "alice-laptop", generate=True)
    assert alice_res["ok"] is True
    assert alice_res["generated"] is True
    alice_key_path = Path(alice_res["private_key_path"])
    assert alice_key_path == fleet_dir / ".bay-keys" / "signers" / "alice-laptop.ed25519.key"
    assert stat.S_IMODE(alice_key_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(alice_key_path.parent.stat().st_mode) == 0o700
    assert ".bay-keys/" in (fleet_dir / ".gitignore").read_text(encoding="utf-8")

    # Public keys file retains legacy key AND never leaks private key
    pub_doc = json.loads((fleet_dir / KEYS_PUBLIC_FILE).read_text(encoding="utf-8"))
    assert pub_doc["signing_public_key_b64"] == legacy_pub
    assert pub_doc["authorized_signers"]["alice-laptop"] == alice_res["public_key_b64"]
    alice_priv = json.loads(alice_key_path.read_text(encoding="utf-8"))["private_key_b64"]
    assert alice_priv not in json.dumps(pub_doc)

    # 2. Register external public key for bob (no local private key written)
    bob_pub, bob_priv = generate_signing_keypair()
    bob_res = add_signer_key(fleet_dir, "bob-ci", public_key_b64=bob_pub)
    assert bob_res["ok"] is True
    assert bob_res["private_key_path"] is None

    # Invalid signer names & bad public keys are rejected
    with pytest.raises(BayError):
        add_signer_key(fleet_dir, "../escape", generate=True)
    with pytest.raises(BayError):
        add_signer_key(fleet_dir, "badpub", public_key_b64="not-base64!!!")
    with pytest.raises(BayError):
        add_signer_key(fleet_dir, "missing-opt")

    # 3. load_local_signing_key checks explicit signer, then hostname, then signing.ed25519.key
    loaded_alice = load_local_signing_key(fleet_dir, signer_name="alice-laptop")
    assert loaded_alice == (alice_priv, "alice-laptop")

    monkeypatch.setattr("bay_cli.v3_control.socket.gethostname", lambda: "alice-laptop.example.com")
    assert load_local_signing_key(fleet_dir) == (alice_priv, "alice-laptop")

    monkeypatch.setattr("bay_cli.v3_control.socket.gethostname", lambda: "unknown-host")
    fallback_loaded = load_local_signing_key(fleet_dir)
    assert fallback_loaded is not None
    assert fallback_loaded[1] == init_res["signing_key_id"]

    # When signing.ed25519.key is present, it takes precedence over legacy signing.key
    ed_pub, ed_priv = generate_signing_keypair()
    del ed_pub
    (fleet_dir / ".bay-keys" / "signing.ed25519.key").write_text(
        json.dumps({"key_id": "fleet-ed", "private_key_b64": ed_priv}) + "\n",
        encoding="utf-8",
    )
    assert load_local_signing_key(fleet_dir) == (ed_priv, "fleet-ed")

    # 4. list_signer_keys reflects both signers + local private key flags + legacy key
    listed = list_signer_keys(fleet_dir)
    assert listed["ok"] is True
    assert set(listed["authorized_signers"]) == {"alice-laptop", "bob-ci"}
    by_name = {entry["name"]: entry for entry in listed["signers"]}
    assert by_name["alice-laptop"]["has_local_private_key"] is True
    assert by_name["bob-ci"]["has_local_private_key"] is False
    assert listed["legacy_signing_public_key_b64"] == legacy_pub

    # 5. Live BaydHTTPServer multi-signer apply + revocation enforcement
    manifests_alice = compile_fleet_manifests(
        fleet_dir, "prod", box="eu1", signer_key_id="alice-laptop"
    )
    assert verify_manifest_any(manifests_alice["eu1"], listed["authorized_signers"]) == (
        True,
        "alice-laptop",
    )
    manifests_bob = compile_fleet_manifests(
        fleet_dir,
        "prod",
        box="eu1",
        signing_private_key_b64=bob_priv,
        signer_key_id="bob-ci",
    )

    eu1_priv = (fleet_dir / KEYS_PRIVATE_DIR / "box-eu1.key").read_text(encoding="utf-8").strip()

    with running_bayd(
        tmp_path / "before-revoke",
        box_name="eu1",
        authorized_signers=listed["authorized_signers"],
        require_signed_manifests=True,
        box_private_key_b64=eu1_priv,
        bearer_token="tok-multi",
    ) as (url, _docker, _srv):
        client = BaydClient(url, box_name="eu1", bearer_token="tok-multi")
        plan_a = client.plan(manifests_alice["eu1"])
        assert plan_a["verified_signer"] == "alice-laptop"
        apply_a = client.apply(manifests_alice["eu1"])
        assert apply_a["ok"] is True
        assert apply_a["verified_signer"] == "alice-laptop"
        plan_b = client.plan(manifests_bob["eu1"])
        assert plan_b["verified_signer"] == "bob-ci"

    # Revoke bob-ci -> bob gets HTTP 403 while alice stays valid
    revoked = revoke_signer_key(fleet_dir, "bob-ci")
    assert revoked["ok"] is True
    assert revoked["remaining_signers"] == ["alice-laptop"]

    with running_bayd(
        tmp_path / "after-revoke",
        box_name="eu1",
        authorized_signers=revoked["authorized_signers"],
        require_signed_manifests=True,
        box_private_key_b64=eu1_priv,
        bearer_token="tok-multi",
    ) as (url2, _docker2, _srv2):
        client2 = BaydClient(url2, box_name="eu1", bearer_token="tok-multi")
        assert client2.plan(manifests_alice["eu1"])["verified_signer"] == "alice-laptop"
        with pytest.raises(BaydClientError) as exc_info:
            client2.plan(manifests_bob["eu1"])
        assert exc_info.value.status_code == 403

    # 6. CLI commands: bay v3 keys add-signer / list / revoke-signer
    cli_fleet = tmp_path / "cli-fleet"
    _write_ha_fleet(cli_fleet)
    runner = CliRunner()
    root_app = typer.Typer()
    root_app.add_typer(v3_cmd.v3_app, name="v3")

    r_add_gen = runner.invoke(
        root_app,
        ["v3", "keys", "add-signer", "op1", "--generate", "--fleet", str(cli_fleet), "--json"],
    )
    assert r_add_gen.exit_code == 0, r_add_gen.output
    add_gen_doc = json.loads(r_add_gen.stdout)
    assert add_gen_doc["ok"] is True
    assert add_gen_doc["signer"] == "op1"
    assert Path(add_gen_doc["private_key_path"]).is_file()
    assert ".bay-keys/" in (cli_fleet / ".gitignore").read_text(encoding="utf-8")

    op2_pub, _ = generate_signing_keypair()
    r_add_pub = runner.invoke(
        root_app,
        [
            "v3",
            "keys",
            "add-signer",
            "op2",
            "--pub",
            op2_pub,
            "--fleet",
            str(cli_fleet),
            "--json",
        ],
    )
    assert r_add_pub.exit_code == 0, r_add_pub.output
    assert json.loads(r_add_pub.stdout)["signer"] == "op2"

    r_list = runner.invoke(
        root_app,
        ["v3", "keys", "list", "--fleet", str(cli_fleet), "--json"],
    )
    assert r_list.exit_code == 0, r_list.output
    list_doc = json.loads(r_list.stdout)
    assert sorted(list_doc["authorized_signers"].keys()) == ["op1", "op2"]

    r_revoke = runner.invoke(
        root_app,
        ["v3", "keys", "revoke-signer", "op2", "--fleet", str(cli_fleet), "--json"],
    )
    assert r_revoke.exit_code == 0, r_revoke.output
    assert json.loads(r_revoke.stdout)["remaining_signers"] == ["op1"]

    r_revoke_missing = runner.invoke(
        root_app,
        ["v3", "keys", "revoke-signer", "does-not-exist", "--fleet", str(cli_fleet), "--json"],
    )
    assert r_revoke_missing.exit_code != 0
    assert json.loads(r_revoke_missing.stdout)["ok"] is False
