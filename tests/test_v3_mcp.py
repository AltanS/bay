"""Tests for native Bay v3 MCP JSON-RPC 2.0 stdio server (``bay mcp``)."""
from __future__ import annotations

import io
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

from bay_cli.v3_client import BaydClient
from bay_cli.v3_control import KEYS_PRIVATE_DIR, create_approval_record, init_v3_keys
from bay_cli.v3_mcp import (
    ERR_INVALID_PARAMS,
    ERR_METHOD_NOT_FOUND,
    ERR_PARSE,
    MCP_SERVER_NAME,
    BayMcpServer,
)
from bay_reconcile.models import ContainerSpec, ContainerState, ReconcilerConfig
from bay_spec import PolicySpec
from bayd import BaydConfig, create_server


class McpFakeDocker:
    """In-memory DockerClient for MCP loopback integration tests."""

    def __init__(self) -> None:
        self.containers: dict[str, ContainerState] = {}
        self.raw_attrs: dict[str, dict[str, Any]] = {}
        self.container_logs: dict[str, str] = {}
        self.fail_on_create: set[str] = set()

    def observe(self, managed_label: str) -> dict[str, ContainerState]:
        del managed_label
        return dict(self.containers)

    def create(self, spec: ContainerSpec, *, name_override: str | None = None) -> None:
        name = name_override or spec.name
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
            self.raw_attrs[name] = {"State": {"ExitCode": 1, "OOMKilled": False}}
            self.container_logs[name] = "crash!\nDB_PASSWORD=very-secret\n"
            raise RuntimeError(f"{name} exited 1")
        self.containers[name] = ContainerState(
            name=name,
            exists=True,
            image=spec.image,
            config_hash=spec.config_hash,
            status="running",
            health="healthy",
            managed=True,
            restart_count=0,
            image_id=f"sha256:{'2' * 64}",
            local_image_id=f"sha256:{'2' * 64}",
            env=dict(spec.env),
            labels=dict(spec.labels),
        )
        self.container_logs[name] = "boot ok\nAPI_SECRET=mcp-hidden-secret\nready\n"

    def start(self, name: str) -> None:
        if name in self.containers:
            self.containers[name] = replace(self.containers[name], status="running")

    def stop(self, name: str, *, timeout: int = 10) -> None:
        del timeout
        if name in self.containers:
            self.containers[name] = replace(self.containers[name], status="exited")

    def remove(self, name: str) -> None:
        self.containers.pop(name, None)

    def rename(self, old: str, new: str) -> None:
        self.containers[new] = replace(self.containers.pop(old), name=new)

    def flush_logs(
        self, unit: str, *, timeout: float, systemctl: str = "/usr/bin/systemctl"
    ) -> None:
        del unit, timeout, systemctl

    def inspect(self, name: str) -> ContainerState:
        return self.containers.get(name, ContainerState(name=name, exists=False))

    def inspect_raw(self, name: str) -> dict[str, Any]:
        return self.raw_attrs.get(name, {})

    def logs(self, name: str, *, tail: int = 200) -> str:
        return "\n".join(self.container_logs.get(name, "").splitlines()[-tail:])

    def pull(self, image: str) -> None:
        del image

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


@contextmanager
def _mcp_fleet_and_server(
    tmp_path: Path,
    *,
    policy: PolicySpec | None = None,
) -> Iterator[tuple[Path, McpFakeDocker, BayMcpServer, dict[str, Any]]]:
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir(parents=True)
    (fleet_dir / "bay.fleet.toml").write_text(
        """
name = "mcp-fleet"
format = 2
default_box = "eu1"
default_domain = "example.com"

[boxes.eu1]
env = "prod"
tailnet_ip = "100.64.0.31"
""",
        encoding="utf-8",
    )
    proj_dir = fleet_dir / "projects" / "api"
    proj_dir.mkdir(parents=True)
    # `internal`: v3 containers have no Traefik labels, so `direct_up` refuses a routed app.
    (proj_dir / "bay.toml").write_text(
        """
name = "api"
fleet = "mcp-fleet"
image = "ghcr.io/example/api:v1"
port = 8080
zero_downtime = true

[access]
mode = "internal"

[deploy.prod]
box = "eu1"
domain = "api.example.com"
""",
        encoding="utf-8",
    )

    keys = init_v3_keys(fleet_dir)
    sign_pub = keys["signing_public_key_b64"]
    box_priv = (fleet_dir / KEYS_PRIVATE_DIR / "box-eu1.key").read_text(encoding="utf-8").strip()

    docker = McpFakeDocker()
    base = tmp_path / "bayd"
    cfg = BaydConfig(
        listen_host="127.0.0.1",
        listen_port=0,
        box_name="eu1",
        env="prod",
        state_dir=base / "state",
        receipts_dir=base / "receipts",
        forensics_dir=base / "forensics",
        env_dir=base / "env",
        config_dir=base / "config",
        signing_public_key_b64=sign_pub,
        require_signed_manifests=True,
        box_private_key_b64=box_priv,
        bearer_token="mcp-token",
        reconciler_config=ReconcilerConfig(healthcheck_timeout=0.05, healthcheck_poll=0.01),
    )
    http_server = create_server(cfg, docker_client=docker)
    port = http_server.server_address[1]
    thread = threading.Thread(target=http_server.serve_forever, daemon=True)
    thread.start()
    try:
        client = BaydClient(f"http://127.0.0.1:{port}", box_name="eu1", bearer_token="mcp-token")
        mcp = BayMcpServer(
            default_fleet_dir=fleet_dir,
            policy=policy,
            box_clients={"eu1": client},
        )
        yield fleet_dir, docker, mcp, keys
    finally:
        http_server.shutdown()
        http_server.server_close()
        thread.join(timeout=2)


def test_mcp_protocol_initialize_ping_tools_list_and_errors(tmp_path: Path) -> None:
    with _mcp_fleet_and_server(tmp_path) as (_fleet_dir, _docker, mcp, _keys):
        stdin_lines = "\n".join(
            [
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2024-11-05"},
                    }
                ),
                # Notification has no id -> must not emit a response
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
                json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}),
                json.dumps({"jsonrpc": "2.0", "id": 4, "method": "unknown/method"}),
                "{not valid json",
            ]
        ) + "\n"

        out_buf = io.StringIO()
        mcp.serve(stdin=io.StringIO(stdin_lines), stdout=out_buf)

        responses = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
        assert len(responses) == 5

        init_resp = responses[0]
        assert init_resp["id"] == 1
        assert init_resp["result"]["serverInfo"]["name"] == MCP_SERVER_NAME
        assert "tools" in init_resp["result"]["capabilities"]

        assert responses[1] == {"jsonrpc": "2.0", "id": 2, "result": {}}

        tools = responses[2]["result"]["tools"]
        tool_names = {t["name"] for t in tools}
        assert tool_names == {
            "bay_fleet_status",
            "bay_plan",
            "bay_forensics_list",
            "bay_forensics_get",
            "bay_logs",
            "bay_acl_audit",
            "bay_apply",
        }
        # All tools except bay_apply are marked readOnlyHint=True
        for t in tools:
            if t["name"] == "bay_apply":
                assert t["annotations"]["readOnlyHint"] is False
            else:
                assert t["annotations"]["readOnlyHint"] is True

        assert responses[3]["error"]["code"] == ERR_METHOD_NOT_FOUND
        assert responses[4]["error"]["code"] == ERR_PARSE

        # Unknown tool & missing params return proper JSON-RPC error codes
        bad_tool = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "nonexistent_tool", "arguments": {}},
            }
        )
        assert bad_tool is not None
        assert bad_tool["error"]["code"] == ERR_METHOD_NOT_FOUND

        bad_params = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "bay_plan", "arguments": {}},
            }
        )
        assert bad_params is not None
        assert bad_params["error"]["code"] == ERR_INVALID_PARAMS


def test_mcp_read_tools_and_strict_policy_gate_on_bay_apply(tmp_path: Path) -> None:
    with _mcp_fleet_and_server(
        tmp_path,
        policy=PolicySpec(
            auto_allowed_risks=("low",),
            require_human_approval=("high", "critical"),
            max_auto_blast_radius=3,
        ),
    ) as (fleet_dir, docker, mcp, keys):
        # 1. Read-only bay_plan
        plan_resp = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "bay_plan", "arguments": {"env": "prod"}},
            }
        )
        assert plan_resp is not None
        plan_data = plan_resp["result"]["structuredContent"]
        assert plan_resp["result"]["isError"] is False
        assert plan_data["ok"] is True
        assert plan_data["policy_evaluation"]["auto_approvable"] is True

        # 2. Low-risk auto-approvable bay_apply succeeds
        apply_ok = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "bay_apply", "arguments": {"env": "prod"}},
            }
        )
        assert apply_ok is not None
        assert apply_ok["result"]["isError"] is False
        assert apply_ok["result"]["structuredContent"]["ok"] is True
        assert "api" in docker.containers

        # 3. Read-only bay_fleet_status & scrubbed bay_logs & bay_acl_audit
        status_resp = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "bay_fleet_status", "arguments": {"env": "prod"}},
            }
        )
        assert status_resp is not None
        assert status_resp["result"]["structuredContent"]["summary"]["containers_running"] == 1

        logs_resp = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "bay_logs", "arguments": {"env": "prod", "service": "api"}},
            }
        )
        assert logs_resp is not None
        logs_text = logs_resp["result"]["structuredContent"]["boxes"]["eu1"]["logs"]
        assert "[REDACTED]" in logs_text
        assert "mcp-hidden-secret" not in logs_text

        acl_resp = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "bay_acl_audit", "arguments": {}},
            }
        )
        assert acl_resp is not None
        assert acl_resp["result"]["structuredContent"]["ok"] is True

        # 4. Seed an orphaned managed container -> remove_orphans=True is HIGH risk!
        docker.containers["legacy-orphan"] = ContainerState(
            name="legacy-orphan",
            exists=True,
            image="ghcr.io/example/old:v1",
            config_hash="oldhash",
            status="running",
            health="healthy",
            managed=True,
        )

        # High-risk bay_apply without human approval MUST BE REFUSED!
        refused_resp = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "bay_apply",
                    "arguments": {"env": "prod", "remove_orphans": True},
                },
            }
        )
        assert refused_resp is not None
        assert refused_resp["result"]["isError"] is True
        refused_body = refused_resp["result"]["structuredContent"]
        assert refused_body["ok"] is False
        assert refused_body["policy_refused"] is True
        assert refused_body["policy_evaluation"]["risk"] == "high"
        # Orphan container MUST STILL EXIST (not touched!)
        assert "legacy-orphan" in docker.containers

        # Supplying a bogus approval token is STILL refused fail-closed
        bad_tok_resp = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "bay_apply",
                    "arguments": {
                        "env": "prod",
                        "remove_orphans": True,
                        "approval_token": "not-a-valid-signature",
                    },
                },
            }
        )
        assert bad_tok_resp is not None
        assert bad_tok_resp["result"]["isError"] is True
        assert "legacy-orphan" in docker.containers

        # Compute exact plan and sign a human approval record with Ed25519 key
        hr_plan = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {
                    "name": "bay_plan",
                    "arguments": {"env": "prod", "remove_orphans": True},
                },
            }
        )
        assert hr_plan is not None
        sign_priv = (
            (fleet_dir / KEYS_PRIVATE_DIR / "signing.key").read_text(encoding="utf-8").strip()
        )
        approval_rec = create_approval_record(
            hr_plan["result"]["structuredContent"],
            private_key_b64=sign_priv,
            approver="human@example.com",
            signer_key_id=keys["signing_key_id"],
        )

        # Now high-risk bay_apply WITH valid signed approval_record succeeds!
        approved_resp = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {
                    "name": "bay_apply",
                    "arguments": {
                        "env": "prod",
                        "remove_orphans": True,
                        "approval_record": approval_rec,
                    },
                },
            }
        )
        assert approved_resp is not None
        assert approved_resp["result"]["isError"] is False
        assert approved_resp["result"]["structuredContent"]["ok"] is True
        assert "legacy-orphan" not in docker.containers

        # 5. Forensics list & get tools
        flist = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "bay_forensics_list", "arguments": {"env": "prod"}},
            }
        )
        assert flist is not None
        assert flist["result"]["structuredContent"]["ok"] is True

        # Trigger a failing container to create a forensic bundle, then fetch via bay_forensics_get
        docker.fail_on_create.add("api")
        (fleet_dir / "projects" / "api" / "bay.toml").write_text(
            """
name = "api"
fleet = "mcp-fleet"
image = "ghcr.io/example/api:v2-broken"
port = 8080
zero_downtime = true

[access]
mode = "internal"

[deploy.prod]
box = "eu1"
domain = "api.example.com"
""",
            encoding="utf-8",
        )
        mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "bay_apply", "arguments": {"env": "prod"}},
            }
        )
        flist2 = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {"name": "bay_forensics_list", "arguments": {"env": "prod"}},
            }
        )
        assert flist2 is not None
        bundles = flist2["result"]["structuredContent"]["forensics"]
        assert len(bundles) >= 1
        bid = bundles[0]["bundle_id"]

        fget = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {
                    "name": "bay_forensics_get",
                    "arguments": {"env": "prod", "bundle_id": bid},
                },
            }
        )
        assert fget is not None
        assert fget["result"]["structuredContent"]["ok"] is True
        assert fget["result"]["structuredContent"]["forensic"]["bundle_id"] == bid
