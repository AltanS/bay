"""Regression tests for real-world Debian 13 & Bay v3 findings."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from bay_cli import cli
from bay_cli.commands.doctor import _inventory_host_vars, _parse_inventory
from bay_cli.context import fleets_root
from bay_cli.inventory import InventoryConfig
from bay_cli.v3_client import (
    DEFAULT_APPLY_TIMEOUT,
    AutoFallbackClient,
    BaydClient,
    BaydClientError,
)
from bay_cli.v3_control import (
    _extract_vault_secrets_for_projects,
    direct_plan,
    init_v3_keys,
    target_boxes_for_env,
)
from bay_reconcile.executor import _recreate
from bay_reconcile.models import ContainerSpec, ReconcilerConfig
from bay_spec.models import HostManifest, PolicySpec

runner = CliRunner()


class _FakeDockerStartFailure:
    """Fake DockerClient where create() creates the container, then start() fails."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.existing: set[str] = {"hello"}

    def pull(self, image: str) -> None:
        self.calls.append(("pull", image))

    def stop(self, name: str, *, timeout: int = 30) -> None:
        self.calls.append(("stop", name))

    def rename(self, old: str, new: str) -> None:
        self.calls.append(("rename", (old, new)))
        if new in self.existing:
            raise RuntimeError(f"409 Conflict: container {new} already exists")
        self.existing.discard(old)
        self.existing.add(new)

    def remove(self, name: str) -> None:
        self.calls.append(("remove", name))
        self.existing.discard(name)

    def create(self, spec: ContainerSpec) -> None:
        self.calls.append(("create", spec.name))
        self.existing.add(spec.name)
        raise RuntimeError("start failed: network missing")

    def start(self, name: str) -> None:
        self.calls.append(("start", name))


def test_recreate_removes_failed_replacement_before_restoring_rollback() -> None:
    client = _FakeDockerStartFailure()
    spec = ContainerSpec(name="hello", type="service", image="nginx:alpine", config_hash="abc123")
    with pytest.raises(RuntimeError, match="start failed"):
        _recreate(spec, client, ReconcilerConfig(stop_timeout=5))  # type: ignore[arg-type]

    # Must remove failed replacement `hello` on 409 conflict and restore rollback
    assert ("remove", "hello") in client.calls
    assert "hello" in client.existing
    assert "hello-bay-rollback" not in client.existing
    assert ("start", "hello") in client.calls


def test_bayd_client_apply_timeout_and_no_ssh_fallback_on_timeout() -> None:
    client = BaydClient("http://127.0.0.1:9443", timeout=30.0)
    assert client.apply_timeout == DEFAULT_APPLY_TIMEOUT
    assert client.apply_timeout >= 180.0

    class _TimeoutBayd:
        def apply(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            raise BaydClientError("timed out", status_code=None, timed_out=True)

    class _ConnectFailBayd:
        def apply(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            raise BaydClientError(
                "connection refused", status_code=None, timed_out=False, connect_failed=True
            )

    class _FakeSsh:
        def __init__(self) -> None:
            self.called = False

        def apply(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            self.called = True
            return {"ok": True, "via": "ssh"}

    manifest = HostManifest(
        fleet_name="demo",
        box_name="main",
        env="production",
        manifest_id="m1",
    )

    ssh1 = _FakeSsh()
    auto_timeout = AutoFallbackClient(_TimeoutBayd(), ssh1)  # type: ignore[arg-type]
    with pytest.raises(BaydClientError, match="timed out"):
        auto_timeout.apply(manifest)
    assert ssh1.called is False

    ssh2 = _FakeSsh()
    auto_connect = AutoFallbackClient(_ConnectFailBayd(), ssh2)  # type: ignore[arg-type]
    res = auto_connect.apply(manifest)
    assert ssh2.called is True
    assert res["via"] == "ssh"


def test_fleets_root_honors_xdg_config_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    xdg = tmp_path / "custom-xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    assert fleets_root() == xdg / "bay" / "fleets"


def test_fleet_validate_honors_global_fleet_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet_dir = tmp_path / "myfleet"
    fleet_dir.mkdir()
    (fleet_dir / "bay.fleet.toml").write_text(
        'format = 2\nname = "demo"\ndefault_box = "main"\n'
        'default_domain = "example.com"\nprimary_env = "production"\n\n'
        '[boxes.main]\nenv = "production"\n',
        encoding="utf-8",
    )
    other_dir = tmp_path / "elsewhere"
    other_dir.mkdir()
    monkeypatch.chdir(other_dir)
    monkeypatch.delenv("BAY_FLEET", raising=False)

    res = runner.invoke(cli.app, ["--fleet", str(fleet_dir), "fleet", "validate", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data == {"ok": True, "violations": []}


def test_inventory_and_doctor_parse_quoted_ansible_ssh_common_args(tmp_path: Path) -> None:
    inv_path = tmp_path / "production"
    inv_path.write_text(
        "[production]\n"
        "main ansible_host=198.51.100.10 ansible_ssh_common_args='-o ProxyJump=bastion'\n"
        "\n"
        "[production:vars]\n"
        "ansible_user=bay-admin\n",
        encoding="utf-8",
    )
    inv = InventoryConfig()
    inv.load(inv_path)
    hosts = inv.list_hosts()
    assert len(hosts) == 1
    assert hosts[0]["name"] == "main"
    assert hosts[0]["ip"] == "198.51.100.10"

    assert _parse_inventory(inv_path) == ["main"]
    hvars = _inventory_host_vars(inv_path, "main")
    assert hvars["ansible_host"] == "198.51.100.10"
    assert hvars["ansible_ssh_common_args"] == "-o ProxyJump=bastion"
    assert hvars["ansible_user"] == "bay-admin"


def test_v3_inherits_state_endpoint_and_vault_secrets(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    (fleet_dir / "group_vars" / "production").mkdir(parents=True)
    (fleet_dir / "bay.v3.state.json").write_text(
        json.dumps(
            {
                "boxes": {
                    "main": {"engine": "bayd", "endpoint": "http://100.64.0.9:9443"},
                }
            }
        ),
        encoding="utf-8",
    )
    fleet_doc = {"boxes": {"main": {"env": "production"}}}
    boxes = target_boxes_for_env(fleet_doc, "production", fleet_dir=fleet_dir)
    assert boxes["main"]["bayd_url"] == "http://100.64.0.9:9443"

    # Explicit bayd_url in bay.fleet.toml still wins
    fleet_doc_explicit = {
        "boxes": {"main": {"env": "production", "bayd_url": "http://127.0.0.1:19443"}}
    }
    boxes2 = target_boxes_for_env(fleet_doc_explicit, "production", fleet_dir=fleet_dir)
    assert boxes2["main"]["bayd_url"] == "http://127.0.0.1:19443"

    # Plaintext secrets.yml extraction (vault decrypt path uses ansible-vault view)
    (fleet_dir / "group_vars" / "production" / "secrets.yml").write_text(
        "secrets:\n  HELLO_APP_SECRET: topsecret\n  SHARED_API_KEY: shared123\n",
        encoding="utf-8",
    )
    project_docs = [
        {
            "name": "hello",
            "secrets": ["APP_SECRET"],
            "fleet_secrets": ["SHARED_API_KEY"],
        }
    ]
    extracted = _extract_vault_secrets_for_projects(fleet_dir, "production", project_docs)
    assert extracted == {
        "hello": {"APP_SECRET": "topsecret", "SHARED_API_KEY": "shared123"}
    }


def test_direct_plan_next_action_notes_signed_approval_when_signer_configured(
    tmp_path: Path,
) -> None:
    fleet_dir = tmp_path / "fleet"
    (fleet_dir / "projects" / "hello").mkdir(parents=True)
    (fleet_dir / "bay.fleet.toml").write_text(
        'format = 2\nname = "demo"\ndefault_box = "main"\n'
        'default_domain = "example.com"\nprimary_env = "production"\n\n'
        '[boxes.main]\nenv = "production"\n',
        encoding="utf-8",
    )
    (fleet_dir / "projects" / "hello" / "bay.toml").write_text(
        'name = "hello"\nimage = "nginx:alpine"\nport = 80\n'
        '[access]\nmode = "public"\n[deploy.production]\nbox = "main"\n',
        encoding="utf-8",
    )
    init_v3_keys(fleet_dir, boxes=["main"])

    class _FakeClient:
        def plan(self, manifest: HostManifest, *, remove_orphans: bool = False) -> dict[str, Any]:
            return {
                "ok": True,
                "box": "main",
                "actions": [{"container": "hello", "action": "recreate"}],
                "summary": {"recreate": 1},
            }

    res = direct_plan(
        fleet_dir,
        "production",
        policy=PolicySpec(max_auto_blast_radius=0),
        box_clients={"main": _FakeClient()},
    )
    assert res["policy_evaluation"]["requires_human_approval"] is True
    action = res["next_actions"][0]
    assert action["requires_signed_approval_record"] is True
    assert action["argv"][-1] == "<signed-approval-record>"
    assert action["approval_digest"].startswith("sha256:")
