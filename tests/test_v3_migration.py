"""End-to-end tests for the zero-downtime, reversible Bay v2-to-v3 migration system."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import threading
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import jinja2
import yaml
from typer.testing import CliRunner

from bay_cli import console as console_mod
from bay_cli import v3_migrate
from bay_cli.commands import migrate_cmd
from bay_reconcile.models import ContainerSpec, ContainerState, ReconcilerConfig
from bay_reconcile.observe import HASH_LABEL, MANAGED_LABEL, STACK_LABEL
from bay_spec import compile_box_manifest, generate_signing_keypair, sign_manifest
from bayd import BaydConfig, create_server
from bayd.config import config_from_dict

REPO_ROOT = Path(__file__).resolve().parent.parent
ROLE_DIR = REPO_ROOT / "roles" / "bayd"


class V2FakeDockerDaemon:
    """Realistic fake Docker daemon pre-populated with running Bay v2 containers."""

    def __init__(self) -> None:
        self.containers: dict[str, ContainerState] = {}
        self.calls: list[tuple[str, str]] = []
        self.raw_attrs: dict[str, dict[str, Any]] = {}

    def seed_v2_container(
        self,
        spec: ContainerSpec,
        *,
        image_id: str | None = None,
        local_image_id: str | None = None,
        config_hash_override: str | None = None,
    ) -> None:
        """Seed a pre-existing running Bay v2 container with its v2 config-hash label."""
        img_id = image_id or f"sha256:{'a' * 64}"
        loc_id = local_image_id or img_id
        chash = config_hash_override if config_hash_override is not None else spec.config_hash
        labels = {
            MANAGED_LABEL: "true",
            STACK_LABEL: "demo",
            HASH_LABEL: chash,
            **{k: v for k, v in spec.labels.items() if k != HASH_LABEL},
        }
        self.containers[spec.name] = ContainerState(
            name=spec.name,
            exists=True,
            image=spec.image,
            config_hash=chash,
            status="running",
            health="healthy",
            managed=True,
            restart_count=0,
            image_id=img_id,
            local_image_id=loc_id,
            env=dict(spec.env),
            labels=labels,
        )

    def observe(self, managed_label: str) -> dict[str, ContainerState]:
        del managed_label
        return dict(self.containers)

    def create(self, spec: ContainerSpec, *, name_override: str | None = None) -> None:
        name = name_override or spec.name
        self.calls.append(("create", name))
        img_id = f"sha256:{'b' * 64}"
        self.containers[name] = ContainerState(
            name=name,
            exists=True,
            image=spec.image,
            config_hash=spec.config_hash,
            status="running",
            health="healthy",
            managed=True,
            restart_count=0,
            image_id=img_id,
            local_image_id=img_id,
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

    def rename(self, old: str, new: str) -> None:
        self.calls.append(("rename", f"{old}->{new}"))
        st = self.containers.pop(old)
        self.containers[new] = replace(st, name=new)

    def inspect(self, name: str) -> ContainerState:
        return self.containers.get(name, ContainerState(name=name, exists=False))

    def inspect_raw(self, name: str) -> dict[str, Any]:
        return self.raw_attrs.get(name, {})

    def pull(self, image: str) -> None:
        self.calls.append(("pull", image))

    def flush_logs(
        self, unit: str, *, timeout: float, systemctl: str = "/usr/bin/systemctl"
    ) -> None:
        del timeout, systemctl
        self.calls.append(("flush_logs", unit))

    def image_id(self, ref: str) -> str | None:
        del ref
        return f"sha256:{'a' * 64}"

    def image_tags(self, image_id: str) -> list[str]:
        del image_id
        return []

    @property
    def mutating_calls(self) -> list[tuple[str, str]]:
        return [c for c in self.calls if c[0] in {"create", "start", "stop", "remove", "rename"}]


def _make_sample_fleet(tmp_path: Path) -> Path:
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir(parents=True)
    (fleet_dir / "bay.fleet.toml").write_text(
        """\
name = "demo"
format = 2
default_box = "eu2"
default_domain = "example.com"

[boxes.staging]
env = "staging"

[boxes.eu2]
env = "production"

[boxes.na]
env = "production"

[boxes.eu]
env = "production"

[boxes.infra]
env = "production"
role = "infra"
headscale = true
""",
        encoding="utf-8",
    )
    (fleet_dir / "bay.compat.json").write_text(
        json.dumps({"compat_version": 1, "deployed_with": "2.29.1"}, indent=2) + "\n",
        encoding="utf-8",
    )
    (fleet_dir / "group_vars" / "all").mkdir(parents=True)
    (fleet_dir / "group_vars" / "all" / "services.yml").write_text(
        "---\nservices:\n  api:\n    image: ghcr.io/example/api:1.0\n",
        encoding="utf-8",
    )

    for proj, box in (("api", "eu2"), ("web", "eu2"), ("worker", "na")):
        pdir = fleet_dir / "projects" / proj
        pdir.mkdir(parents=True)
        (pdir / "bay.lock").write_text(
            json.dumps(
                {
                    "lock_version": 2,
                    "envs": {
                        "production": {
                            "box": box,
                            "containers": {proj: proj},
                        }
                    },
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    return fleet_dir


def _seed_v2_receipt(receipts_dir: Path, *, env: str = "production", box: str = "eu2") -> Path:
    receipts_dir.mkdir(parents=True, exist_ok=True)
    path = receipts_dir / f"{env}.json"
    v2_receipt = {
        "receipt_version": 1,
        "env": env,
        "box": box,
        "deployed_at": "2026-06-01T10:00:00Z",
        "framework_version": "2.29.1",
        "framework_commit": None,
        "fleet_commit": "abc1234",
        "fleet_dirty": False,
        "result": "ok",
        "containers": [
            {
                "name": "api",
                "image": "ghcr.io/example/api:1.0",
                "image_ref": "ghcr.io/example/api:1.0",
                "commit": None,
                "commit_source": None,
                "commit_tags": None,
                "config_hash": "legacy-v2-hash",
                "action": "noop",
                "failed": False,
                "healthy": True,
            }
        ],
    }
    path.write_text(json.dumps(v2_receipt, indent=2) + "\n", encoding="utf-8")
    return path


@contextmanager
def _running_bayd_server(
    tmp_path: Path,
    *,
    docker: V2FakeDockerDaemon,
    signing_public_key_b64: str,
    box_private_key_b64: str,
    bearer_token: str = "bayd-test-token",
    box_name: str = "eu2",
    env: str = "production",
) -> Iterator[tuple[str, Path]]:
    receipts_dir = tmp_path / "var-lib-bay" / "receipts"
    _seed_v2_receipt(receipts_dir, env=env, box=box_name)

    cfg = BaydConfig(
        listen_host="127.0.0.1",
        listen_port=0,
        box_name=box_name,
        env=env,
        state_dir=tmp_path / "var-lib-bay" / "bayd",
        receipts_dir=receipts_dir,
        forensics_dir=tmp_path / "var-lib-bay" / "forensics",
        env_dir=tmp_path / "etc-bay" / "env",
        config_dir=tmp_path / "etc-bay" / "config",
        stack="demo",
        signing_public_key_b64=signing_public_key_b64,
        require_signed_manifests=True,
        box_private_key_b64=box_private_key_b64,
        bearer_token=bearer_token,
        reconciler_config=ReconcilerConfig(healthcheck_timeout=0.05, healthcheck_poll=0.01),
    )
    server = create_server(cfg, docker_client=docker)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[0], server.server_address[1]
    base_url = f"http://{host}:{port}"
    try:
        yield base_url, receipts_dir
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def _load_private_keys(fleet_dir: Path, box_name: str) -> tuple[str, str, str]:
    signing_doc = json.loads(
        (fleet_dir / ".bay-keys" / "signing.ed25519.key").read_text(encoding="utf-8")
    )
    box_doc = json.loads(
        (fleet_dir / ".bay-keys" / "boxes" / f"{box_name}.x25519.key").read_text(encoding="utf-8")
    )
    return (
        str(signing_doc["private_key_b64"]),
        str(signing_doc["key_id"]),
        str(box_doc["private_key_b64"]),
    )


def _compile_signed_v3_manifest(
    *,
    box_name: str,
    env: str,
    box_public_key_b64: str,
    signing_private_key_b64: str,
    signer_key_id: str,
    env_dir: str,
    api_image: str = "ghcr.io/example/api:1.0",
    api_secret: str = "db-pass-v2",
) -> Any:
    return compile_box_manifest(
        fleet_name="demo",
        box_name=box_name,
        env=env,
        fleet_commit="deadbeef01",
        manifest_id="mf-cutover-eu2",
        env_dir=env_dir,
        box_public_key_b64=box_public_key_b64,
        signing_private_key_b64=signing_private_key_b64,
        signer_key_id=signer_key_id,
        projects=[
            {
                "name": "api",
                "image": api_image,
                "box": box_name,
                "port": 8080,
                "domain": "api.example.com",
                "zero_downtime": True,
            },
            {
                "name": "web",
                "image": "ghcr.io/example/web:2.1",
                "box": box_name,
                "port": 3000,
                "domain": "app.example.com",
                "zero_downtime": True,
            },
        ],
        secrets={
            "api": {"DATABASE_PASSWORD": api_secret},
            "web": {"SESSION_SECRET": "session-v2"},
        },
    )


# ── 1-5. End-to-End Zero-Downtime Migration & Rollback Tests ─────────────────


def test_end_to_end_zero_downtime_migration_and_rollback(tmp_path: Path) -> None:
    fleet_dir = _make_sample_fleet(tmp_path)

    # 1. Preflight detects all production boxes as v2 (ansible) and puts infra last
    pre = v3_migrate.preflight_fleet(fleet_dir, "production")
    assert pre.ok is True
    assert pre.fleet_name == "demo"
    assert pre.compat_version == "2.29.1"
    assert pre.lockfiles_checked == 3
    assert set(pre.v2_boxes) == {"eu", "eu2", "infra", "na"}
    assert pre.v3_boxes == ()
    assert pre.recommended_order[-1] == "infra"
    assert pre.to_dict()["ok"] is True

    # 2. prepare_box_migration creates 0600 private keys in .bay-keys/ and public bay.v3.keys.json
    prep = v3_migrate.prepare_box_migration(fleet_dir, "eu2", endpoint="http://100.64.0.22:9443")
    assert prep["ok"] is True
    assert prep["signing_key_created"] is True
    assert prep["box_key_created"] is True
    assert prep["ansible_role_vars"]["bayd_enabled"] is True
    assert prep["ansible_role_vars"]["bayd_traefik_provider_enabled"] is False

    priv_dir = fleet_dir / ".bay-keys"
    signing_priv_file = priv_dir / "signing.ed25519.key"
    box_priv_file = priv_dir / "boxes" / "eu2.x25519.key"
    pub_keys_file = fleet_dir / "bay.v3.keys.json"

    assert stat.S_IMODE(priv_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(signing_priv_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(box_priv_file.stat().st_mode) == 0o600
    assert (priv_dir / ".gitignore").read_text(encoding="utf-8").strip() == "*"
    assert ".bay-keys/" in (fleet_dir / ".gitignore").read_text(encoding="utf-8")
    assert prep["ansible_role_vars"]["bayd_authorized_signers"] == {}
    pub_doc = json.loads(pub_keys_file.read_text(encoding="utf-8"))
    assert "private_key_b64" not in json.dumps(pub_doc)
    assert pub_doc["signing_public_key_b64"] == prep["signing_public_key_b64"]
    assert pub_doc["boxes"]["eu2"]["public_key_b64"] == prep["box_public_key_b64"]

    # Idempotent re-run preserves existing keys
    prep_again = v3_migrate.prepare_box_migration(fleet_dir, "eu2")
    assert prep_again["signing_key_created"] is False
    assert prep_again["box_key_created"] is False
    assert prep_again["signing_public_key_b64"] == prep["signing_public_key_b64"]
    assert prep_again["box_public_key_b64"] == prep["box_public_key_b64"]

    signing_priv, signing_key_id, box_priv = _load_private_keys(fleet_dir, "eu2")
    env_dir = str(tmp_path / "etc-bay" / "env")
    manifest = _compile_signed_v3_manifest(
        box_name="eu2",
        env="production",
        box_public_key_b64=prep["box_public_key_b64"],
        signing_private_key_b64=signing_priv,
        signer_key_id=signing_key_id,
        env_dir=env_dir,
    )

    # Pre-populate realistic v2 containers matching the exact com.bay.config-hash
    docker = V2FakeDockerDaemon()
    for cspec in manifest.containers:
        docker.seed_v2_container(cspec)

    bearer = "bayd-test-token"
    with _running_bayd_server(
        tmp_path,
        docker=docker,
        signing_public_key_b64=prep["signing_public_key_b64"],
        box_private_key_b64=box_priv,
        bearer_token=bearer,
        box_name="eu2",
        env="production",
    ) as (base_url, receipts_dir):
        # 3a. verify_zero_restart_adoption proves 100% NoOp adoption
        adopt = v3_migrate.verify_zero_restart_adoption(manifest, base_url, token=bearer)
        assert adopt.ok is True
        assert adopt.safe_for_zero_downtime_cutover is True
        assert adopt.would_recreate == ()
        assert set(adopt.zero_restart_adopted) == {"api", "web"}
        assert docker.mutating_calls == []

        # 3b. Drift detection blocks cutover cleanly with 0 container mutations!
        drifted_manifest = _compile_signed_v3_manifest(
            box_name="eu2",
            env="production",
            box_public_key_b64=prep["box_public_key_b64"],
            signing_private_key_b64=signing_priv,
            signer_key_id=signing_key_id,
            env_dir=env_dir,
            api_secret="rotated-new-secret-causing-hash-drift",
        )
        drift_adopt = v3_migrate.verify_zero_restart_adoption(
            drifted_manifest, base_url, token=bearer
        )
        assert drift_adopt.ok is True
        assert drift_adopt.safe_for_zero_downtime_cutover is False
        assert len(drift_adopt.would_recreate) == 1
        assert drift_adopt.would_recreate[0]["name"] == "api"
        assert any(
            str(r).startswith("config_hash:") for r in drift_adopt.would_recreate[0]["reasons"]
        )

        blocked = v3_migrate.cutover_box(
            fleet_dir,
            "eu2",
            base_url,
            manifest=drifted_manifest,
            token=bearer,
        )
        assert blocked.ok is False
        assert blocked.engine == "ansible"
        assert blocked.refused_reason is not None
        assert "api" in blocked.refused_reason
        assert blocked.apply_result is None
        assert docker.mutating_calls == []
        assert v3_migrate.box_engine(fleet_dir, "eu2") == "ansible"

        # 4. Zero-downtime cutover applies signed manifest with 0 container stops/removes/recreates
        res = v3_migrate.cutover_box(
            fleet_dir,
            "eu2",
            base_url,
            manifest=manifest,
            token=bearer,
        )
        assert res.ok is True
        assert res.engine == "bayd"
        assert res.receipt_verified is True
        assert res.migrated_at is not None
        assert res.to_dict()["engine"] == "bayd"
        assert docker.mutating_calls == [], f"expected 0 restarts, got {docker.mutating_calls}"

        # Box state updated atomically to bayd while other boxes remain on v2 ansible
        assert v3_migrate.box_engine(fleet_dir, "eu2") == "bayd"
        assert v3_migrate.box_engine(fleet_dir, "na") == "ansible"
        assert v3_migrate.box_engine(fleet_dir, "infra") == "ansible"

        # Preflight now shows mixed v2/v3 coexistence
        mid = v3_migrate.preflight_fleet(fleet_dir, "production")
        assert mid.v3_boxes == ("eu2",)
        assert set(mid.v2_boxes) == {"eu", "infra", "na"}

        # Receipt on disk remains v2-readable and previous v2 receipt preserved
        receipt_doc = json.loads((receipts_dir / "production.json").read_text(encoding="utf-8"))
        assert receipt_doc["receipt_version"] == 1
        assert receipt_doc["env"] == "production"
        assert receipt_doc["box"] == "eu2"
        assert receipt_doc["result"] == "ok"
        assert {c["name"] for c in receipt_doc["containers"]} == {"api", "web"}
        assert all(c["action"] == "noop" for c in receipt_doc["containers"])
        assert (receipts_dir / "production.prev.json").is_file()

        # 5. Rollback cleanly reverts engine back to v2 ansible without touching containers/receipts
        rb = v3_migrate.rollback_box_to_v2(
            fleet_dir,
            "eu2",
            reason="operator rollback verification",
        )
        assert rb["ok"] is True
        assert rb["previous_engine"] == "bayd"
        assert rb["engine"] == "ansible"
        assert rb["v2_artifacts_intact"] is True
        assert rb["lockfiles_valid"] is True
        assert rb["services_yml_present"] is True
        assert v3_migrate.box_engine(fleet_dir, "eu2") == "ansible"
        assert docker.mutating_calls == []
        assert (receipts_dir / "production.json").is_file()


def test_cutover_allow_recreate_override_and_auto_sign(tmp_path: Path) -> None:
    fleet_dir = _make_sample_fleet(tmp_path)
    prep = v3_migrate.prepare_box_migration(fleet_dir, "eu2")
    signing_priv, signing_key_id, box_priv = _load_private_keys(fleet_dir, "eu2")

    # Build an UNSIGNED manifest — cutover_box should sign it using .bay-keys/ automatically
    unsigned_manifest = compile_box_manifest(
        fleet_name="demo",
        box_name="eu2",
        env="production",
        manifest_id="mf-recreate-1",
        box_public_key_b64=prep["box_public_key_b64"],
        projects=[
            {
                "name": "api",
                "image": "ghcr.io/example/api:2.0",
                "box": "eu2",
                "port": 8080,
                "zero_downtime": True,
            }
        ],
    )
    assert unsigned_manifest.signature is None

    # Seed an older v2 container with a different config_hash
    docker = V2FakeDockerDaemon()
    docker.seed_v2_container(unsigned_manifest.containers[0], config_hash_override="old-hash")

    with _running_bayd_server(
        tmp_path,
        docker=docker,
        signing_public_key_b64=prep["signing_public_key_b64"],
        box_private_key_b64=box_priv,
        bearer_token="bayd-test-token",
    ) as (base_url, _receipts_dir):
        res = v3_migrate.cutover_box(
            fleet_dir,
            "eu2",
            base_url,
            allow_recreate=True,
            manifest=unsigned_manifest,
            token="bayd-test-token",
        )
        assert res.ok is True
        assert res.engine == "bayd"
        assert res.adoption_report.safe_for_zero_downtime_cutover is False
        assert len(docker.mutating_calls) > 0

    # Unused variables acknowledged
    assert signing_priv and signing_key_id


# ── 6. Typer CLI Sub-App Tests (--json local + global) ───────────────────────


def test_migrate_cli_commands_and_json_contract(tmp_path: Path) -> None:
    fleet_dir = _make_sample_fleet(tmp_path)
    runner = CliRunner()

    # preflight --json
    res_pre = runner.invoke(
        migrate_cmd.app,
        ["preflight", "--env", "production", "--fleet", str(fleet_dir), "--json"],
    )
    assert res_pre.exit_code == 0, res_pre.stdout
    pre_doc = json.loads(res_pre.stdout)
    assert pre_doc["ok"] is True
    assert "eu2" in pre_doc["v2_boxes"]

    # prepare --json (also test global console.set_json_mode)
    console_mod.set_json_mode(True)
    try:
        res_prep = runner.invoke(
            migrate_cmd.app,
            ["prepare", "eu2", "--fleet", str(fleet_dir)],
        )
    finally:
        console_mod.set_json_mode(False)
    assert res_prep.exit_code == 0, res_prep.stdout
    prep_doc = json.loads(res_prep.stdout)
    assert prep_doc["ok"] is True
    assert prep_doc["box_name"] == "eu2"

    signing_priv, signing_key_id, box_priv = _load_private_keys(fleet_dir, "eu2")
    manifest = _compile_signed_v3_manifest(
        box_name="eu2",
        env="production",
        box_public_key_b64=prep_doc["box_public_key_b64"],
        signing_private_key_b64=signing_priv,
        signer_key_id=signing_key_id,
        env_dir=str(tmp_path / "etc-bay" / "env"),
    )
    manifest_file = tmp_path / "eu2.manifest.json"
    manifest_file.write_text(manifest.to_json(indent=2), encoding="utf-8")

    docker = V2FakeDockerDaemon()
    for cspec in manifest.containers:
        docker.seed_v2_container(cspec)

    with _running_bayd_server(
        tmp_path,
        docker=docker,
        signing_public_key_b64=prep_doc["signing_public_key_b64"],
        box_private_key_b64=box_priv,
        bearer_token="bayd-test-token",
    ) as (base_url, _receipts_dir):
        # verify --json
        res_ver = runner.invoke(
            migrate_cmd.app,
            [
                "verify",
                "eu2",
                "--endpoint",
                base_url,
                "--manifest",
                str(manifest_file),
                "--token",
                "bayd-test-token",
                "--fleet",
                str(fleet_dir),
                "--json",
            ],
        )
        assert res_ver.exit_code == 0, res_ver.stdout
        ver_doc = json.loads(res_ver.stdout)
        assert ver_doc["safe_for_zero_downtime_cutover"] is True

        # cutover --json
        res_cut = runner.invoke(
            migrate_cmd.app,
            [
                "cutover",
                "eu2",
                "--endpoint",
                base_url,
                "--manifest",
                str(manifest_file),
                "--token",
                "bayd-test-token",
                "--fleet",
                str(fleet_dir),
                "--json",
            ],
        )
        assert res_cut.exit_code == 0, res_cut.stdout
        cut_doc = json.loads(res_cut.stdout)
        assert cut_doc["ok"] is True
        assert cut_doc["engine"] == "bayd"

        # status --json
        res_st = runner.invoke(
            migrate_cmd.app,
            ["status", "--env", "production", "--fleet", str(fleet_dir), "--json"],
        )
        assert res_st.exit_code == 0, res_st.stdout
        st_doc = json.loads(res_st.stdout)
        assert st_doc["v3_count"] == 1
        assert st_doc["v2_count"] == 3

        # rollback --json
        res_rb = runner.invoke(
            migrate_cmd.app,
            [
                "rollback",
                "eu2",
                "--reason",
                "cli rollback test",
                "--fleet",
                str(fleet_dir),
                "--json",
            ],
        )
        assert res_rb.exit_code == 0, res_rb.stdout
        rb_doc = json.loads(res_rb.stdout)
        assert rb_doc["ok"] is True
        assert rb_doc["engine"] == "ansible"

    assert sign_manifest is not None


# ── 7. Ansible Role roles/bayd/ Lint, Structure & Template Tests ──────────────


def _jinja_env() -> jinja2.Environment:
    import shlex

    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(ROLE_DIR / "templates")),
        undefined=jinja2.StrictUndefined,
        keep_trailing_newline=True,
    )
    env.filters["bool"] = lambda v: bool(v)
    env.filters["quote"] = shlex.quote
    return env


def test_bayd_role_structure_and_defaults() -> None:
    defaults = yaml.safe_load((ROLE_DIR / "defaults" / "main.yml").read_text(encoding="utf-8"))
    assert defaults["bayd_enabled"] is False
    assert defaults["bayd_port"] == 9443
    assert defaults["bayd_state_dir"] == "/var/lib/bay/bayd"
    assert defaults["bayd_forensics_dir"] == "/var/lib/bay/forensics"
    assert defaults["bayd_traefik_provider_enabled"] is False
    assert defaults["bayd_pitr_wal_enabled"] is False
    assert defaults["bayd_pitr_wal_bucket"] == ""
    assert defaults["bayd_auth_mode"] == "bearer"
    assert defaults["bayd_allowed_devices"] == []
    assert defaults["bayd_authorized_signers"] == {}

    tasks = yaml.safe_load((ROLE_DIR / "tasks" / "main.yml").read_text(encoding="utf-8"))
    assert isinstance(tasks, list) and len(tasks) == 2

    enable_block = tasks[0]
    rollback_block = tasks[1]
    assert enable_block["when"] == "bayd_enabled | bool"
    assert rollback_block["when"] == "not (bayd_enabled | bool)"

    # Verify secret templates have no_log: true and mode 0600
    enable_tasks = enable_block["block"]
    by_dest = {
        t.get("ansible.builtin.template", {}).get("dest"): t
        for t in enable_tasks
        if isinstance(t, dict) and "ansible.builtin.template" in t
    }
    assert by_dest["/etc/bay/bayd.toml"]["no_log"] is True
    assert by_dest["/etc/bay/bayd.toml"]["ansible.builtin.template"]["mode"] == "0600"
    assert by_dest["/etc/bay/bayd.env"]["no_log"] is True
    assert by_dest["/etc/bay/bayd.env"]["ansible.builtin.template"]["mode"] == "0600"

    # Verify rollback stops/disables bayd.service and removes bayd-provider.yml
    rb_tasks = rollback_block["block"]
    rb_modules = [
        next(k for k in t if k.startswith("ansible.builtin."))
        for t in rb_tasks
        if isinstance(t, dict)
    ]
    assert "ansible.builtin.systemd_service" in rb_modules
    assert "ansible.builtin.file" in rb_modules
    # Must never contain any docker container module
    role_text = (ROLE_DIR / "tasks" / "main.yml").read_text(encoding="utf-8")
    assert "docker_container" not in role_text


def test_bayd_role_templates_render_and_validate(tmp_path: Path) -> None:
    jenv = _jinja_env()
    ctx: dict[str, Any] = {
        "ansible_managed": "Managed by Bay",
        "bayd_bind_ip": "100.64.0.22",
        "bayd_port": 9443,
        "bayd_box_name": "eu2",
        "bayd_env": "production",
        "bayd_state_dir": "/var/lib/bay/bayd",
        "bayd_receipts_dir": "/var/lib/bay/receipts",
        "bayd_forensics_dir": "/var/lib/bay/forensics",
        "bayd_env_dir": "/etc/bay/env",
        "bayd_config_dir": "/etc/bay/config",
        "bayd_install_dir": "/opt/demo/.bayd",
        "bayd_managed_label": "bay.managed",
        "bayd_stack": "demo",
        "bayd_require_signed_manifests": True,
        "bayd_signing_public_key_b64": "test-pub-key",
        "bayd_box_private_key_b64": "test-box-key",
        "bayd_auth_mode": "both",
        "bayd_bearer_token": "test-bearer-token",
        "bayd_allowed_devices": ["ops-laptop.tailnet.internal"],
        "bayd_auto_rollback_on_failure": True,
        "bayd_circuit_breaker_threshold": 3,
        "bayd_circuit_breaker_cooldown_seconds": 900,
        "bayd_max_log_lines": 200,
        "bayd_github_webhook_secrets": {"example/api": "hook-secret"},
        "bayd_service_user": "root",
        "bayd_service_group": "root",
        "bayd_python_bin": "/usr/bin/python3",
        "bayd_traefik_poll_interval": "5s",
        "bayd_pitr_wal_bucket": "backups-example",
        "bayd_pitr_wal_prefix": "wal/eu2",
        "bayd_pitr_wal_endpoint": "https://s3.example.com",
        "bayd_pitr_wal_pg_container": "postgres",
        "bayd_pitr_wal_pg_data_dir": "/var/lib/postgresql/data",
    }

    alice_pub, _ = generate_signing_keypair()
    ci_pub, _ = generate_signing_keypair()
    ctx["bayd_authorized_signers"] = {
        "alice-laptop": alice_pub,
        "ci.github": ci_pub,
    }

    # bayd.toml.j2 parses via tomllib AND bayd.config.config_from_dict
    toml_text = jenv.get_template("bayd.toml.j2").render(**ctx)
    assert "[auth.authorized_signers]" in toml_text
    parsed_toml = tomllib.loads(toml_text)
    bayd_cfg = config_from_dict(parsed_toml)
    assert bayd_cfg.listen_host == "100.64.0.22"
    assert bayd_cfg.listen_port == 9443
    assert bayd_cfg.box_name == "eu2"
    assert bayd_cfg.require_signed_manifests is True
    assert bayd_cfg.allow_insecure_no_auth is False
    assert bayd_cfg.bearer_token == "test-bearer-token"
    assert bayd_cfg.allowed_tailnet_devices == ("ops-laptop.tailnet.internal",)
    assert bayd_cfg.github_webhook_secrets == {"example/api": "hook-secret"}
    assert bayd_cfg.authorized_signers == {
        "alice-laptop": alice_pub,
        "ci.github": ci_pub,
    }

    # When bayd_authorized_signers is empty, [auth.authorized_signers] is omitted
    ctx_no_signers = {**ctx, "bayd_authorized_signers": {}}
    toml_empty = jenv.get_template("bayd.toml.j2").render(**ctx_no_signers)
    assert "[auth.authorized_signers]" not in toml_empty
    assert config_from_dict(tomllib.loads(toml_empty)).authorized_signers == {}

    # bayd.env.j2
    env_text = jenv.get_template("bayd.env.j2").render(**ctx)
    assert "BAYD_AUTH_MODE=both" in env_text
    assert "BAYD_BEARER_TOKEN=test-bearer-token" in env_text

    # bayd.service.j2
    unit_text = jenv.get_template("bayd.service.j2").render(**ctx)
    assert "Type=simple" in unit_text
    assert "Restart=on-failure" in unit_text
    assert "-m bayd --config /etc/bay/bayd.toml" in unit_text

    # bayd-provider.yml.j2 parses as valid YAML
    provider_text = jenv.get_template("bayd-provider.yml.j2").render(**ctx)
    provider_doc = yaml.safe_load(provider_text)
    assert (
        provider_doc["providers"]["http"]["endpoint"]
        == "http://100.64.0.22:9443/v1/traefik/config"
    )
    assert (
        provider_doc["providers"]["http"]["headers"]["Authorization"] == "Bearer test-bearer-token"
    )

    # Postgres WAL archive & PITR restore scripts pass `bash -n`
    for tmpl_name in ("bay-pg-wal-archive.sh.j2", "bay-pg-pitr-restore.sh.j2"):
        rendered = jenv.get_template(tmpl_name).render(**ctx)
        script_path = tmp_path / tmpl_name.removesuffix(".j2")
        script_path.write_text(rendered, encoding="utf-8")
        proc = subprocess.run(
            ["bash", "-n", str(script_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"{tmpl_name} failed bash -n: {proc.stderr}"


def test_bayd_role_passes_ansible_lint(tmp_path: Path) -> None:
    env = dict(os.environ)
    env["ANSIBLE_LOCAL_TEMP"] = str(tmp_path / "ansible-tmp")
    env["ANSIBLE_HOME"] = str(tmp_path / "ansible-home")
    env["XDG_CACHE_HOME"] = str(tmp_path / "xdg-cache")

    lint_bin = REPO_ROOT / ".venv" / "bin" / "ansible-lint"
    cmd = [str(lint_bin), "roles/bayd"] if lint_bin.is_file() else ["ansible-lint", "roles/bayd"]
    proc = subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"ansible-lint failed:\n{proc.stdout}\n{proc.stderr}"
    assert "0 failure(s), 0 warning(s)" in (proc.stdout + proc.stderr)


# ── 8. Edge-case, Image Drift, Injected Client & Fast-Import Guards ──────────


def test_image_drift_blocks_cutover_and_unreachable_bayd_is_graceful(tmp_path: Path) -> None:
    fleet_dir = _make_sample_fleet(tmp_path)
    prep = v3_migrate.prepare_box_migration(fleet_dir, "eu2")
    signing_priv, signing_key_id, box_priv = _load_private_keys(fleet_dir, "eu2")
    manifest = _compile_signed_v3_manifest(
        box_name="eu2",
        env="production",
        box_public_key_b64=prep["box_public_key_b64"],
        signing_private_key_b64=signing_priv,
        signer_key_id=signing_key_id,
        env_dir=str(tmp_path / "etc-bay" / "env"),
    )

    docker = V2FakeDockerDaemon()
    # Matching config_hash, but image_id != local_image_id -> image drift!
    docker.seed_v2_container(
        manifest.containers[0],
        image_id=f"sha256:{'1' * 64}",
        local_image_id=f"sha256:{'2' * 64}",
    )
    docker.seed_v2_container(manifest.containers[1])

    with _running_bayd_server(
        tmp_path,
        docker=docker,
        signing_public_key_b64=prep["signing_public_key_b64"],
        box_private_key_b64=box_priv,
        bearer_token="bayd-test-token",
    ) as (base_url, _receipts_dir):
        report = v3_migrate.verify_zero_restart_adoption(
            manifest, base_url, token="bayd-test-token"
        )
        assert report.ok is True
        assert report.safe_for_zero_downtime_cutover is False
        assert len(report.would_recreate) == 1
        assert report.would_recreate[0]["name"] == "api"
        assert report.would_recreate[0]["image_drifted"] is True

        blocked = v3_migrate.cutover_box(
            fleet_dir, "eu2", base_url, manifest=manifest, token="bayd-test-token"
        )
        assert blocked.ok is False
        assert docker.mutating_calls == []

    # After server closes, verify returns ok=False gracefully (no uncaught exception)
    unreachable = v3_migrate.verify_zero_restart_adoption(
        manifest, base_url, token="bayd-test-token", timeout=1.0
    )
    assert unreachable.ok is False
    assert unreachable.safe_for_zero_downtime_cutover is False
    assert unreachable.error is not None


def test_preflight_catches_invalid_lockfile_and_missing_fleet(tmp_path: Path) -> None:
    missing = v3_migrate.preflight_fleet(tmp_path / "nope", "production")
    assert missing.ok is False
    assert missing.issues

    fleet_dir = _make_sample_fleet(tmp_path)
    (fleet_dir / "projects" / "api" / "bay.lock").write_text("{not-json", encoding="utf-8")
    bad = v3_migrate.preflight_fleet(fleet_dir, "production")
    assert bad.ok is False
    assert any("bay.lock" in issue for issue in bad.issues)


def test_migration_modules_never_import_requests_or_ruamel_at_top_level() -> None:
    for rel in ("src/bay_cli/v3_migrate.py", "src/bay_cli/commands/migrate_cmd.py"):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "import requests" not in src
        assert "from requests" not in src
        assert "ruamel" not in src


def test_prepare_box_migration_preserves_authorized_signers_and_updates_gitignore(
    tmp_path: Path,
) -> None:
    from bay_cli.v3_control import add_signer_key

    fleet_dir = _make_sample_fleet(tmp_path)
    alice_pub, _ = generate_signing_keypair()
    add_signer_key(fleet_dir, "alice-laptop", public_key_b64=alice_pub)

    # Remove .gitignore to confirm prepare_box_migration guarantees .bay-keys/ is present
    (fleet_dir / ".gitignore").unlink()
    prep = v3_migrate.prepare_box_migration(fleet_dir, "eu2")
    assert prep["ok"] is True
    assert ".bay-keys/" in (fleet_dir / ".gitignore").read_text(encoding="utf-8")
    assert prep["ansible_role_vars"]["bayd_authorized_signers"] == {"alice-laptop": alice_pub}
    assert prep["ansible_role_vars"]["bayd_require_signed_manifests"] is True

    pub_doc = json.loads((fleet_dir / "bay.v3.keys.json").read_text(encoding="utf-8"))
    assert pub_doc["authorized_signers"] == {"alice-laptop": alice_pub}

