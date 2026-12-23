"""Compatibility names for the MCP server, which now lives in :mod:`bay_cli.mcp`.

``serve_mcp_stdio`` starts the new server. ``BayMcpServer`` and ``_tool_definitions`` are
the v3.4 server with its seven tools, ``bay_apply`` included. ``bay mcp`` no longer uses
them, because they accept any ``fleet_dir`` and run every call on the reading thread.
They stay for callers that import them.
"""
from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any, TextIO

from bay_cli.mcp.protocol import (
    ERR_INVALID_PARAMS,
    ERR_INVALID_REQUEST,
    ERR_METHOD_NOT_FOUND,
    ERR_PARSE,
    MCP_SERVER_NAME,
    SUPPORTED_PROTOCOL_VERSIONS,
    negotiate_protocol_version,
    server_version,
)
from bay_cli.mcp.protocol import jsonrpc_error as _jsonrpc_error
from bay_cli.mcp.protocol import jsonrpc_result as _jsonrpc_result
from bay_cli.v3_control import (
    ClientFactory,
    audit_fleet_acl,
    direct_forensics,
    direct_logs,
    direct_plan,
    direct_status,
    direct_up,
)
from bay_spec.models import PolicySpec

MCP_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]
MCP_SERVER_VERSION = server_version()

__all__ = [
    "ERR_INVALID_PARAMS",
    "ERR_INVALID_REQUEST",
    "ERR_METHOD_NOT_FOUND",
    "ERR_PARSE",
    "MCP_PROTOCOL_VERSION",
    "MCP_SERVER_NAME",
    "MCP_SERVER_VERSION",
    "BayMcpServer",
    "serve_mcp_stdio",
]


def _tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "bay_fleet_status",
            "description": (
                "Inspect live fleet health, container states, receipts, and Prometheus "
                "metrics directly across all boxes in an environment."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "env": {"type": "string", "description": "Target environment (e.g. prod)."},
                    "box": {"type": "string", "description": "Optional single box filter."},
                    "fleet_dir": {
                        "type": "string",
                        "description": "Optional fleet directory override.",
                    },
                },
                "required": ["env"],
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "bay_plan",
            "description": (
                "Compute a direct-to-box reconcile plan and PolicySpec risk/blast-radius "
                "evaluation without mutating any host."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "env": {"type": "string", "description": "Target environment (e.g. prod)."},
                    "box": {"type": "string", "description": "Optional single box filter."},
                    "project": {"type": "string", "description": "Optional single project filter."},
                    "remove_orphans": {"type": "boolean", "default": False},
                    "fleet_dir": {
                        "type": "string",
                        "description": "Optional fleet directory override.",
                    },
                },
                "required": ["env"],
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "bay_forensics_list",
            "description": "List persisted crash forensic bundles captured by bayd.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "env": {"type": "string", "description": "Target environment."},
                    "box": {"type": "string", "description": "Optional single box filter."},
                    "fleet_dir": {
                        "type": "string",
                        "description": "Optional fleet directory override.",
                    },
                },
                "required": ["env"],
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "bay_forensics_get",
            "description": (
                "Fetch a complete crash forensic bundle "
                "(exit code, OOM status, scrubbed log tail)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "env": {"type": "string", "description": "Target environment."},
                    "bundle_id": {
                        "type": "string",
                        "description": "Forensic bundle ID to retrieve.",
                    },
                    "box": {"type": "string", "description": "Optional single box filter."},
                    "fleet_dir": {
                        "type": "string",
                        "description": "Optional fleet directory override.",
                    },
                },
                "required": ["env", "bundle_id"],
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "bay_logs",
            "description": (
                "Fetch container logs directly from bayd (redacted/scrubbed by default)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "env": {"type": "string", "description": "Target environment."},
                    "service": {"type": "string", "description": "Container/service name."},
                    "box": {"type": "string", "description": "Optional single box filter."},
                    "tail": {"type": "integer", "default": 200, "minimum": 1, "maximum": 5000},
                    "scrub": {"type": "boolean", "default": True},
                    "fleet_dir": {
                        "type": "string",
                        "description": "Optional fleet directory override.",
                    },
                },
                "required": ["env", "service"],
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "bay_acl_audit",
            "description": (
                "Compile and bidirectionally audit the fleet's Headscale ACL policy for "
                "inbound/outbound half-listing bugs and undefined principals."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "fleet_dir": {
                        "type": "string",
                        "description": "Optional fleet directory override.",
                    },
                    "policy": {
                        "type": "object",
                        "description": "Optional custom Headscale ACL policy JSON object to audit.",
                    },
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "bay_apply",
            "description": (
                "Apply signed manifests directly to boxes. Strictly policy-gated: refuses "
                "any action requiring human approval unless a valid approval_token or "
                "signed approval_record matching the plan approval_digest is supplied."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "env": {"type": "string", "description": "Target environment (e.g. prod)."},
                    "box": {"type": "string", "description": "Optional single box filter."},
                    "project": {"type": "string", "description": "Optional single project filter."},
                    "remove_orphans": {"type": "boolean", "default": False},
                    "approval_token": {
                        "type": "string",
                        "description": (
                            "Optional approval token for plans requiring human approval."
                        ),
                    },
                    "approval_record": {
                        "type": "object",
                        "description": "Optional signed approval record bound to approval_digest.",
                    },
                    "fleet_dir": {
                        "type": "string",
                        "description": "Optional fleet directory override.",
                    },
                },
                "required": ["env"],
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": True},
        },
    ]


def _tool_response(payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, sort_keys=True),
            }
        ],
        "structuredContent": payload,
        "isError": is_error,
    }


class BayMcpServer:
    """The v3.4 server. New code uses :class:`bay_cli.mcp.server.BayMcpServer`."""

    def __init__(
        self,
        *,
        default_fleet_dir: Path | str | None = None,
        policy: PolicySpec | None = None,
        secrets: Mapping[str, Mapping[str, str]] | None = None,
        box_clients: Mapping[str, Any] | None = None,
        client_factory: ClientFactory | None = None,
    ) -> None:
        self.default_fleet_dir = Path(default_fleet_dir) if default_fleet_dir else None
        self.policy = policy
        self.secrets = secrets
        self.box_clients = box_clients
        self.client_factory = client_factory
        self._tools = _tool_definitions()

    def _resolve_fleet(self, args: Mapping[str, Any]) -> Path:
        raw = args.get("fleet_dir")
        if isinstance(raw, str) and raw.strip():
            return Path(raw.strip())
        if self.default_fleet_dir is not None:
            return self.default_fleet_dir
        return Path.cwd()

    def _require_str(self, args: Mapping[str, Any], key: str) -> str:
        val = args.get(key)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"missing or empty required string argument {key!r}")
        return val.strip()

    def _optional_str(self, args: Mapping[str, Any], key: str) -> str | None:
        val = args.get(key)
        if val is None:
            return None
        if not isinstance(val, str):
            raise ValueError(f"argument {key!r} must be a string")
        cleaned = val.strip()
        return cleaned or None

    def _dispatch_tool(self, name: str, args: Mapping[str, Any]) -> dict[str, Any]:
        fleet_dir = self._resolve_fleet(args)

        if name == "bay_fleet_status":
            env = self._require_str(args, "env")
            box = self._optional_str(args, "box")
            res = direct_status(
                fleet_dir,
                env,
                box=box,
                box_clients=self.box_clients,
                client_factory=self.client_factory,
            )
            return _tool_response(res, is_error=not bool(res.get("ok", False)))

        if name == "bay_plan":
            env = self._require_str(args, "env")
            box = self._optional_str(args, "box")
            project = self._optional_str(args, "project")
            remove_orphans = bool(args.get("remove_orphans", False))
            res = direct_plan(
                fleet_dir,
                env,
                box=box,
                project=project,
                remove_orphans=remove_orphans,
                secrets=self.secrets,
                policy=self.policy,
                box_clients=self.box_clients,
                client_factory=self.client_factory,
            )
            return _tool_response(res, is_error=not bool(res.get("ok", False)))

        if name == "bay_forensics_list":
            env = self._require_str(args, "env")
            box = self._optional_str(args, "box")
            res = direct_forensics(
                fleet_dir,
                env,
                box=box,
                box_clients=self.box_clients,
                client_factory=self.client_factory,
            )
            return _tool_response(res, is_error=not bool(res.get("ok", False)))

        if name == "bay_forensics_get":
            env = self._require_str(args, "env")
            bundle_id = self._require_str(args, "bundle_id")
            box = self._optional_str(args, "box")
            res = direct_forensics(
                fleet_dir,
                env,
                box=box,
                bundle_id=bundle_id,
                box_clients=self.box_clients,
                client_factory=self.client_factory,
            )
            return _tool_response(res, is_error=not bool(res.get("ok", False)))

        if name == "bay_logs":
            env = self._require_str(args, "env")
            service = self._require_str(args, "service")
            box = self._optional_str(args, "box")
            raw_tail = args.get("tail", 200)
            if isinstance(raw_tail, bool) or not isinstance(raw_tail, int):
                raise ValueError("argument 'tail' must be an integer")
            scrub = bool(args.get("scrub", True))
            res = direct_logs(
                fleet_dir,
                env,
                service,
                box=box,
                tail=max(1, min(5000, raw_tail)),
                scrub=scrub,
                box_clients=self.box_clients,
                client_factory=self.client_factory,
            )
            return _tool_response(res, is_error=not bool(res.get("ok", False)))

        if name == "bay_acl_audit":
            raw_policy = args.get("policy")
            if raw_policy is not None and not isinstance(raw_policy, Mapping):
                raise ValueError("argument 'policy' must be a JSON object")
            res = audit_fleet_acl(fleet_dir, policy=raw_policy)
            return _tool_response(res, is_error=False)

        if name == "bay_apply":
            env = self._require_str(args, "env")
            box = self._optional_str(args, "box")
            project = self._optional_str(args, "project")
            remove_orphans = bool(args.get("remove_orphans", False))
            approval_token = self._optional_str(args, "approval_token")
            raw_record = args.get("approval_record")
            if raw_record is not None and not isinstance(raw_record, Mapping):
                raise ValueError("argument 'approval_record' must be a JSON object")

            # Strictly policy-gated via direct_up (pre-plans and enforces PolicySpec fail-closed)
            res = direct_up(
                fleet_dir,
                env,
                box=box,
                project=project,
                remove_orphans=remove_orphans,
                secrets=self.secrets,
                policy=self.policy,
                approval_token=approval_token,
                approval_record=raw_record,
                box_clients=self.box_clients,
                client_factory=self.client_factory,
            )
            return _tool_response(res, is_error=not bool(res.get("ok", False)))

        raise KeyError(f"unknown MCP tool {name!r}")

    def handle_message(self, message: Mapping[str, Any]) -> dict[str, Any] | None:
        """Process one JSON-RPC 2.0 request/notification and return a response dict (or None)."""
        if message.get("jsonrpc") != "2.0":
            return _jsonrpc_error(message.get("id"), ERR_INVALID_REQUEST, "jsonrpc must be '2.0'")

        method = message.get("method")
        if not isinstance(method, str) or not method:
            return _jsonrpc_error(message.get("id"), ERR_INVALID_REQUEST, "missing method")

        has_id = "id" in message
        req_id = message.get("id")
        params = message.get("params")
        if params is not None and not isinstance(params, Mapping):
            if not has_id:
                return None
            return _jsonrpc_error(req_id, ERR_INVALID_PARAMS, "params must be an object")
        params_map: Mapping[str, Any] = params if isinstance(params, Mapping) else {}

        # Notifications carry no id and receive no response
        if not has_id or method.startswith("notifications/"):
            return None

        if method == "initialize":
            return _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": negotiate_protocol_version(
                        params_map.get("protocolVersion")
                    ),
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {
                        "name": MCP_SERVER_NAME,
                        "version": MCP_SERVER_VERSION,
                    },
                },
            )

        if method == "ping":
            return _jsonrpc_result(req_id, {})

        if method == "tools/list":
            return _jsonrpc_result(req_id, {"tools": self._tools})

        if method == "tools/call":
            tool_name = params_map.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                return _jsonrpc_error(req_id, ERR_INVALID_PARAMS, "tools/call requires 'name'")
            tool_args = params_map.get("arguments") or {}
            if not isinstance(tool_args, Mapping):
                return _jsonrpc_error(
                    req_id, ERR_INVALID_PARAMS, "tools/call 'arguments' must be an object"
                )
            try:
                result = self._dispatch_tool(tool_name, tool_args)
                return _jsonrpc_result(req_id, result)
            except KeyError as exc:
                return _jsonrpc_error(req_id, ERR_METHOD_NOT_FOUND, str(exc))
            except ValueError as exc:
                return _jsonrpc_error(req_id, ERR_INVALID_PARAMS, str(exc))
            except Exception as exc:  # noqa: BLE001
                return _jsonrpc_result(
                    req_id,
                    _tool_response({"ok": False, "error": str(exc)}, is_error=True),
                )

        return _jsonrpc_error(req_id, ERR_METHOD_NOT_FOUND, f"unknown method {method!r}")

    def serve(
        self,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
    ) -> None:
        """Run the newline-delimited JSON-RPC 2.0 loop over stdio until EOF."""
        in_stream = stdin or sys.stdin
        out_stream = stdout or sys.stdout

        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except ValueError as exc:
                resp = _jsonrpc_error(None, ERR_PARSE, f"parse error: {exc}")
                out_stream.write(json.dumps(resp, sort_keys=True) + "\n")
                out_stream.flush()
                continue
            if not isinstance(parsed, Mapping):
                resp = _jsonrpc_error(
                    None, ERR_INVALID_REQUEST, "JSON-RPC payload must be an object"
                )
                out_stream.write(json.dumps(resp, sort_keys=True) + "\n")
                out_stream.flush()
                continue

            reply = self.handle_message(parsed)
            if reply is not None:
                out_stream.write(json.dumps(reply, sort_keys=True) + "\n")
                out_stream.flush()


def serve_mcp_stdio(
    *,
    fleet_dir: Path | str | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> None:
    """Start the current server in read-only mode, locked to ``fleet_dir`` when given."""
    from bay_cli.mcp.config import McpConfig, capture_runtime_env_secrets, resolve_startup_fleet
    from bay_cli.mcp.server import serve_mcp_stdio as serve

    fleet = resolve_startup_fleet(fleet_dir) if fleet_dir is not None else None
    config = McpConfig(
        startup_fleet_dir=fleet.path if fleet else None,
        startup_fleet_name=fleet.name if fleet else None,
        extra_secrets=capture_runtime_env_secrets(),
    )
    serve(config, stdin=stdin, stdout=stdout)
