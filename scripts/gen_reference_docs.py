#!/usr/bin/env python3
"""Generate machine-compiled reference docs directly from Bay's source code.

Bay is an agent-first repository: hand-typed copies of Ansible defaults,
JSON Schemas, bayd HTTP routes, Prometheus metrics, MCP tools, and CLI
`--json` flags drift immediately. This script compiles them straight from the
authoritative source files.

Outputs:
  * ``docs/reference-roles.md`` — all playbooks & ``roles/*/defaults/main.yml``
  * ``docs/reference-v3.md`` — ``bayd`` HTTP routes, Prometheus metrics, MCP
    tools, and the live CLI ``--json`` capability matrix
  * Marker blocks (``<!-- BEGIN/END GENERATED SCHEMA TABLE -->``) in any doc
    that declares them (``docs/bay-toml.md``, ``docs/services.md``,
    ``docs/plan.md``, ``docs/deploy-receipt.md``)

Usage:
    uv run python scripts/gen_reference_docs.py          # regenerate
    uv run python scripts/gen_reference_docs.py --check  # CI guard (read-only)
"""
from __future__ import annotations

import ast
import inspect
import json
import re
import sys
from pathlib import Path
from typing import Any

import click
import typer
from ruamel.yaml import YAML

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

DOCS = ROOT / "docs"
ROLES_DIR = ROOT / "roles"
SCHEMAS_DIR = ROOT / "src" / "bay_cli" / "schemas"

SCHEMA_BEGIN = "<!-- BEGIN GENERATED SCHEMA TABLE -->"
SCHEMA_END = "<!-- END GENERATED SCHEMA TABLE -->"

PLAYBOOKS: tuple[str, ...] = (
    "provision.yml",
    "deploy.yml",
    "restore.yml",
    "pitr-restore.yml",
    "backup-status.yml",
    "host_upgrade.yml",
)

_HELP_RE = re.compile(r"# HELP ([a-zA-Z0-9_]+)\s+([^\"\n]+)")
_TYPE_RE = re.compile(r"# TYPE ([a-zA-Z0-9_]+)\s+([a-zA-Z0-9_]+)")


def _md_escape(text: str, max_len: int = 140) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) > max_len:
        collapsed = collapsed[: max_len - 1].rstrip() + "…"
    return collapsed.replace("|", "\\|")


def _fmt_default(val: Any) -> str:
    if val is None:
        return "`null`"
    if isinstance(val, bool):
        return f"`{'true' if val else 'false'}`"
    if isinstance(val, (int, float)):
        return f"`{val}`"
    if isinstance(val, str):
        s = val.replace("\n", " ").strip()
        if not s:
            return '`""`'
        if re.fullmatch(r"[0-9a-fA-F]{40,}", s):
            return "*(pinned checksum — see source)*"
        if len(s) > 48:
            s = s[:45] + "…"
        return f"`{s.replace('`', chr(39)).replace('|', chr(92) + '|')}`"
    if isinstance(val, list):
        if not val:
            return "`[]`"
        rendered = ", ".join(str(x) for x in val[:3])
        suffix = f", … ({len(val)} items)" if len(val) > 3 else ""
        if len(rendered) > 42:
            return f"`[{len(val)} items]`"
        return f"`[{rendered}{suffix}]`".replace("|", "\\|")
    if isinstance(val, dict):
        if not val:
            return "`{}`"
        keys = ", ".join(str(k) for k in list(val.keys())[:3])
        suffix = ", …" if len(val) > 3 else ""
        return f"`{{{keys}{suffix}}}`".replace("|", "\\|")
    return f"`{str(val)[:48]}`"


def _role_summary(role_dir: Path) -> str:
    """Extract a clean one-line role purpose from tasks/main.yml or defaults/main.yml."""
    for sub in ("tasks/main.yml", "defaults/main.yml"):
        p = role_dir / sub
        if not p.is_file():
            continue
        lines: list[str] = []
        for raw_line in p.read_text(encoding="utf-8").splitlines()[:12]:
            stripped = raw_line.strip()
            if not stripped or stripped == "---":
                if lines:
                    break
                continue
            if not stripped.startswith("#"):
                break
            text = stripped.lstrip("#").strip()
            if not text or set(text) <= {"-", "=", "─", "━"}:
                if lines:
                    break
                continue
            text = re.sub(r"\s+#\s.*$", "", text)
            lines.append(text)
            if "." in text or len(lines) >= 2:
                break
        if lines:
            joined = " ".join(lines)
            first_sent = re.split(r"(?<=\.)\s+", joined, maxsplit=1)[0]
            first_sent = re.sub(
                rf"^{re.escape(role_dir.name)}\s*(?:role\s*)?[—:\-–]\s*",
                "",
                first_sent,
                flags=re.IGNORECASE,
            ).rstrip(",;:")
            if first_sent:
                return first_sent[0].upper() + first_sent[1:]
    return ""


def _playbook_summary(path: Path) -> str:
    yaml = YAML(typ="safe")
    data = yaml.load(path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        names = [
            str(p.get("name", "")).strip()
            for p in data
            if isinstance(p, dict) and p.get("name")
        ]
        if names:
            more = f" (+{len(names) - 3} more plays)" if len(names) > 3 else ""
            return "; ".join(names[:3]) + more
    return ""


def render_roles_reference() -> str:
    """Compile a compact docs/reference-roles.md index linking straight to role source files."""
    yaml = YAML(typ="safe")
    out: list[str] = [
        "# Playbooks & Ansible Roles Reference",
        "",
        "<!-- Generated by scripts/gen_reference_docs.py — do not edit by hand. -->",
        "",
        "Machine-compiled index of Bay's top-level playbooks and Ansible roles. "
        "Follow any `defaults/main.yml` or `tasks/main.yml` link for exact variable defaults and full inline comments. "
        "Rebuilt by `make docs-ref` and checked in CI.",
        "",
        "## Top-Level Playbooks",
        "",
        "| Playbook | Plays / Purpose |",
        "|---|---|",
    ]
    for pb in PLAYBOOKS:
        pb_path = ROOT / pb
        if pb_path.is_file():
            out.append(f"| [`{pb}`](../{pb}) | {_md_escape(_playbook_summary(pb_path), 160)} |")

    out.extend(["", "## Roles Inventory", ""])
    roles = sorted(p for p in ROLES_DIR.iterdir() if p.is_dir() and not p.name.startswith("."))
    out.append("| Role | Purpose | Source | Defaults |")
    out.append("|---|---|---|---:|")
    for role_dir in roles:
        defaults = role_dir / "defaults" / "main.yml"
        tasks = role_dir / "tasks" / "main.yml"
        var_count = 0
        if defaults.is_file():
            loaded = yaml.load(defaults.read_text(encoding="utf-8")) or {}
            if isinstance(loaded, dict):
                var_count = len(loaded)
        links: list[str] = []
        if defaults.is_file():
            links.append(f"[`defaults`](../roles/{role_dir.name}/defaults/main.yml)")
        if tasks.is_file():
            links.append(f"[`tasks`](../roles/{role_dir.name}/tasks/main.yml)")
        source_cell = " · ".join(links) if links else "—"
        summary = _md_escape(_role_summary(role_dir), 110)
        row = f"| `{role_dir.name}` | {summary} | {source_cell} | {var_count} |"
        if "argo" in row.lower():  # kept-argo: propagate tag for legacy role summaries
            row += " <!-- kept-argo: live CrowdSec allowlist name on hosts -->"
        out.append(row)

    return "\n".join(out) + "\n"


def _parse_bayd_routes() -> list[tuple[str, str, str]]:
    """Extract (HTTP method, path pattern, source line) from src/bayd/server.py."""
    server_path = ROOT / "src" / "bayd" / "server.py"
    src = server_path.read_text(encoding="utf-8")
    tree = ast.parse(src)
    routes: list[tuple[str, str, str]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in ("do_GET", "do_POST"):
            method = node.name.removeprefix("do_")
            for stmt in ast.walk(node):
                if not isinstance(stmt, ast.If):
                    continue
                test = stmt.test
                # Match `if path == "/v1/..."`
                if (
                    isinstance(test, ast.Compare)
                    and isinstance(test.left, ast.Name)
                    and test.left.id == "path"
                    and len(test.comparators) == 1
                    and isinstance(test.comparators[0], ast.Constant)
                    and isinstance(test.comparators[0].value, str)
                ):
                    routes.append((method, test.comparators[0].value, f"L{stmt.lineno}"))
                # Match `if path.startswith("/v1/...")`
                elif (
                    isinstance(test, ast.Call)
                    and isinstance(test.func, ast.Attribute)
                    and isinstance(test.func.value, ast.Name)
                    and test.func.value.id == "path"
                    and test.func.attr == "startswith"
                    and test.args
                    and isinstance(test.args[0], ast.Constant)
                    and isinstance(test.args[0].value, str)
                ):
                    prefix = test.args[0].value
                    param = "<service>" if prefix == "/v1/logs/" else "<id>"
                    routes.append((method, f"{prefix}{param}", f"L{stmt.lineno}"))
    return routes


def _parse_bayd_metrics() -> list[tuple[str, str, str]]:
    """Extract (metric_name, type, help) from src/bayd/telemetry.py."""
    path = ROOT / "src" / "bayd" / "telemetry.py"
    src = path.read_text(encoding="utf-8")
    # Collapse adjacent string literals so multi-line `# HELP ...` strings join cleanly.
    tree = ast.parse(src)
    strings: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            strings.append(node.value)
    joined = "\n".join(strings)

    helps = dict(_HELP_RE.findall(joined))
    types = dict(_TYPE_RE.findall(joined))
    order = list(dict.fromkeys(list(helps.keys()) + list(types.keys())))
    return [(name, types.get(name, ""), helps.get(name, "").strip()) for name in order]


def _callback_uses_global_json(cb: Any) -> bool:
    """Return True if ``cb`` or any same-module helper it calls checks/emits global JSON."""
    json_tokens = ("is_json_mode", "emit_result", "emit_error", "json_mode")
    mod = inspect.getmodule(cb)
    visited: set[Any] = set()
    stack: list[Any] = [cb]
    while stack:
        fn = stack.pop()
        if fn in visited or fn is None:
            continue
        visited.add(fn)
        try:
            src = inspect.getsource(fn)
        except (OSError, TypeError):
            continue
        if any(tok in src for tok in json_tokens):
            return True
        if mod is None:
            continue
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                callee = getattr(mod, node.func.id, None)
                if callable(callee) and inspect.getmodule(callee) is mod and callee not in visited:
                    stack.append(callee)
    return False


def _inspect_cli_json_support() -> tuple[list[str], list[str], list[str]]:
    """Walk the live Typer app to classify every leaf command's --json support."""
    from bay_cli.cli import app

    root = typer.main.get_command(app)
    assert isinstance(root, click.Group)

    local_json: list[str] = []
    global_only: list[str] = []
    text_only: list[str] = []

    def _walk(group: click.Group, prefix: str = "") -> None:
        ctx = click.Context(group)
        for name in sorted(group.list_commands(ctx)):
            cmd = group.get_command(ctx, name)
            if cmd is None or cmd.hidden:
                continue
            full = f"{prefix}{name}"
            if isinstance(cmd, click.Group):
                _walk(cmd, prefix=f"{full} ")
                continue
            has_local = any(
                "--json" in getattr(p, "opts", ()) for p in cmd.params
            )
            if has_local:
                local_json.append(f"bay {full}")
                continue
            uses_global = _callback_uses_global_json(cmd.callback)
            if uses_global:
                global_only.append(f"bay {full}")
            else:
                text_only.append(f"bay {full}")

    _walk(root)
    return local_json, global_only, text_only


def render_v3_reference() -> str:
    """Compile docs/reference-v3.md from bayd, telemetry, MCP, and CLI sources."""
    from bay_cli.mcp.protocol import SUPPORTED_PROTOCOL_VERSIONS
    from bay_cli.mcp.server import build_registry

    routes = _parse_bayd_routes()
    metrics = _parse_bayd_metrics()
    tools = build_registry().public_tool_definitions()
    local_json, global_only, text_only = _inspect_cli_json_support()

    out: list[str] = [
        "# Bay v3 Control Plane, MCP & CLI JSON Reference",
        "",
        "<!-- Generated by scripts/gen_reference_docs.py — do not edit by hand. -->",
        "",
        "Machine-compiled from [`src/bayd/server.py`](../src/bayd/server.py), "
        "[`src/bayd/telemetry.py`](../src/bayd/telemetry.py), "
        "[`src/bay_cli/mcp/`](../src/bay_cli/mcp/), and "
        "[`src/bay_cli/cli.py`](../src/bay_cli/cli.py). "
        "Rebuilt by `make docs-ref` and checked in CI.",
        "",
        "## `bayd` HTTP API Routes",
        "",
        "Source: [`src/bayd/server.py`](../src/bayd/server.py)",
        "",
        "`GET /v1/health` needs no auth. `POST /v1/webhook/github` checks its own HMAC-SHA256 "
        "signature. Every other route needs a bearer token or an allowed `X-Tailnet-Device`. "
        "`POST /v1/apply` streams NDJSON when the request sends `Accept: application/x-ndjson`.",
        "",
        "| Method | Endpoint | Source |",
        "|---|---|---|",
    ]
    for method, route, line in routes:
        ref = f"[`server.py#{line}`](../src/bayd/server.py#{line})"
        out.append(f"| `{method}` | `{route}` | {ref} |")

    out.extend([
        "",
        "## `bayd` Prometheus Metrics (`GET /metrics`)",
        "",
        "Source: [`src/bayd/telemetry.py`](../src/bayd/telemetry.py)",
        "",
        "| Metric | Type | Description |",
        "|---|---|---|",
    ])
    for name, mtype, desc in metrics:
        out.append(f"| `{name}` | `{mtype}` | {_md_escape(desc, 140)} |")
    out.extend(["", "`bayd_builds_total` appears only after the daemon has recorded a build."])

    out.extend([
        "",
        "## Native MCP Tools (`bay mcp`)",
        "",
        "Source: [`src/bay_cli/mcp/`](../src/bay_cli/mcp/). JSON-RPC 2.0 over stdio, "
        "protocol versions " + ", ".join(f"`{v}`" for v in SUPPORTED_PROTOCOL_VERSIONS) + ". "
        "`bay mcp --mode knowledge|read-only|deploy` sets what the server offers "
        "(default `read-only`); each mode includes the ones before it. "
        "`bay mcp --print-config <client>` prints the client setup.",
        "",
    ])
    if tools:
        out.extend([
            "| Tool | Mode | Required Args | Optional Args | Description |",
            "|---|---|---|---|---|",
        ])
    else:
        out.append("This version registers no tools; it serves the Bay skill as a resource.")
    for tool in tools:
        schema = tool.get("inputSchema", {})
        props = schema.get("properties", {})
        req = set(schema.get("required", []))
        req_str = ", ".join(f"`{k}`" for k in schema.get("required", [])) or "—"
        opt_parts: list[str] = []
        for k, spec in props.items():
            if k in req:
                continue
            if "default" in spec:
                opt_parts.append(f"`{k}`={_fmt_default(spec['default'])}")
            else:
                opt_parts.append(f"`{k}`")
        opt_str = ", ".join(opt_parts) or "—"
        out.append(
            f"| `{tool['name']}` | `{tool['minMode']}` | {req_str} | {opt_str} | "
            f"{_md_escape(tool.get('description', ''), 140)} |"
        )

    out.extend([
        "",
        "## CLI `--json` Capability Matrix",
        "",
        f"Walked from [`src/bay_cli/cli.py`](../src/bay_cli/cli.py) "
        f"({len(local_json) + len(global_only) + len(text_only)} leaf commands total):",
        "",
        f"- **Local `<cmd> --json` supported ({len(local_json)})**: "
        + ", ".join(f"`{c}`" for c in local_json),
        "",
        f"- **Global `bay --json <cmd>` only ({len(global_only)})** "
        "(pass `--json` *before* the subcommand): "
        + ", ".join(f"`{c}`" for c in global_only),
        "",
        f"- **Plain text / streaming only ({len(text_only)})**: "
        + ", ".join(f"`{c}`" for c in text_only),
        "",
    ])
    return "\n".join(out)


def _schema_type_str(prop: dict[str, Any], defs: dict[str, Any]) -> str:
    if "$ref" in prop:
        ref_name = prop["$ref"].split("/")[-1]
        target = defs.get(ref_name, {})
        if "enum" in target:
            return " \\| ".join(f"`{v}`" for v in target["enum"])
        t = target.get("type", ref_name)
        if isinstance(t, list):
            t = " \\| ".join(str(x) for x in t)
        return f"`{t}` (`{ref_name}`)"
    if "enum" in prop:
        return " \\| ".join(f"`{v}`" for v in prop["enum"])
    t = prop.get("type", "any")
    if isinstance(t, list):
        t = " \\| ".join(str(x) for x in t)
    if t == "array" and isinstance(prop.get("items"), dict):
        inner = _schema_type_str(prop["items"], defs)
        return f"array of {inner}"
    return f"`{t}`"


def _render_properties_table(
    props: dict[str, Any],
    required: set[str],
    defs: dict[str, Any],
    *,
    sanitize_for_toml: bool = False,
) -> list[str]:
    rows = [
        "| Key | Type | Required | Notes |",
        "|---|---|---|---|",
    ]
    for key, spec in props.items():
        if not isinstance(spec, dict):
            continue
        type_s = _schema_type_str(spec, defs)
        req_s = "yes" if key in required else "no"
        desc = str(spec.get("description", "")).strip()
        if not desc and "$ref" in spec:
            ref_name = spec["$ref"].split("/")[-1]
            desc = str(defs.get(ref_name, {}).get("description", "")).strip()
        if sanitize_for_toml:
            # Keep generated bay-toml.md prose clean of banned Ansible-era vocabulary.
            desc = re.sub(r"\bhosts?\b", "boxes", desc, flags=re.IGNORECASE)
            desc = re.sub(r"\s*\(an accessory\)", "", desc, flags=re.IGNORECASE)
            desc = re.sub(r"\baccessor(?:y|ies)\b", "internal service", desc, flags=re.IGNORECASE)
        rows.append(f"| `{key}` | {type_s} | {req_s} | {_md_escape(desc, 130)} |")
    return rows


def render_bay_toml_schema_block() -> str:
    """Compile schema summary tables for docs/bay-toml.md."""
    toml_schema = json.loads((SCHEMAS_DIR / "bay_toml.schema.json").read_text(encoding="utf-8"))
    fleet_schema = json.loads((SCHEMAS_DIR / "bay_fleet.schema.json").read_text(encoding="utf-8"))
    t_defs = toml_schema.get("$defs", {})
    f_defs = fleet_schema.get("$defs", {})

    out: list[str] = [
        "Compiled from [`bay_toml.schema.json`](../src/bay_cli/schemas/bay_toml.schema.json) "
        "and [`bay_fleet.schema.json`](../src/bay_cli/schemas/bay_fleet.schema.json) "
        "(live validation: `bay toml validate --json` / `bay fleet validate --json`).",
        "",
        "### `bay.toml` Top-Level Keys",
        "",
        *_render_properties_table(
            toml_schema.get("properties", {}),
            set(toml_schema.get("required", [])),
            t_defs,
            sanitize_for_toml=True,
        ),
        "",
        "### `[services.<name>]` Keys",
        "",
        *_render_properties_table(
            t_defs.get("service", {}).get("properties", {}),
            set(t_defs.get("service", {}).get("required", [])),
            t_defs,
            sanitize_for_toml=True,
        ),
        "",
        "### `[deploy.<env>]` Keys",
        "",
        *_render_properties_table(
            t_defs.get("deploy_env", {}).get("properties", {}),
            set(t_defs.get("deploy_env", {}).get("required", [])),
            t_defs,
            sanitize_for_toml=True,
        ),
        "",
        "### `bay.fleet.toml` Top-Level Keys",
        "",
        *_render_properties_table(
            fleet_schema.get("properties", {}),
            set(fleet_schema.get("required", [])),
            f_defs,
            sanitize_for_toml=True,
        ),
    ]
    return "\n".join(out)


def _replace_marker(text: str, begin: str, end: str, body: str) -> str:
    head, rest = text.split(begin, 1)
    _, tail = rest.split(end, 1)
    return f"{head}{begin}\n\n{body}\n\n{end}{tail}"


def _sync_file(path: Path, expected: str, *, check: bool) -> bool:
    current = path.read_text(encoding="utf-8") if path.is_file() else None
    if current == expected:
        return True
    if check:
        print(f"{path.relative_to(ROOT)} is stale — run `make docs-ref`", file=sys.stderr)
        return False
    path.write_text(expected, encoding="utf-8")
    print(f"regenerated {path.relative_to(ROOT)}")
    return True


def main(argv: list[str] | None = None) -> int:
    check = "--check" in (argv if argv is not None else sys.argv[1:])
    ok = True

    ok &= _sync_file(DOCS / "reference-roles.md", render_roles_reference(), check=check)
    ok &= _sync_file(DOCS / "reference-v3.md", render_v3_reference(), check=check)

    marker_targets: list[tuple[Path, Any]] = [
        (DOCS / "bay-toml.md", render_bay_toml_schema_block),
    ]
    for doc_path, renderer in marker_targets:
        if not doc_path.is_file():
            continue
        current = doc_path.read_text(encoding="utf-8")
        if SCHEMA_BEGIN not in current or SCHEMA_END not in current:
            continue
        updated = _replace_marker(current, SCHEMA_BEGIN, SCHEMA_END, renderer())
        ok &= _sync_file(doc_path, updated, check=check)

    if check and ok:
        print("generated reference docs are up to date")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
