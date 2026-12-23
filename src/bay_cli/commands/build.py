"""Build circuit breaker management — bay build status / reset."""

from __future__ import annotations

import base64
import json
import re
import subprocess
from pathlib import Path
from typing import Annotated, Optional

import typer
import yaml
from rich.table import Table

from bay_cli import ansible as _ansible
from bay_cli import console, secrets_check
from bay_cli.context import Context, context_from
from bay_cli.errors import BayError

app = typer.Typer(help="Inspect and reset the webhook build circuit breaker.")


# ---------------------------------------------------------------------------
# Vault / Telegram helpers
# ---------------------------------------------------------------------------

def _decrypt_vault(cx: Context, env: str) -> dict:
    """Decrypt group_vars/<env>/secrets.yml via .vault_pass.

    Returns parsed YAML dict, or empty dict if vault unavailable.
    Mirrors the pattern in validate.py::_validate_vault_file.
    """
    vault_pass = cx.vault_pass
    vault_file = cx.secrets_file(env)
    if not vault_pass.exists() or not vault_file.exists():
        return {}
    try:
        proc = subprocess.run(
            [
                _ansible.tool("ansible-vault"), "decrypt",
                "--vault-password-file", str(vault_pass),
                "--output=-",
                str(vault_file),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode != 0:
            return {}
        return yaml.safe_load(proc.stdout) or {}
    except (subprocess.TimeoutExpired, FileNotFoundError, Exception):
        return {}


def _read_telegram_creds(cx: Context, env: str) -> tuple[str, str]:
    """Read TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID from vault.

    Returns (token, chat_id). Both empty strings if unavailable.
    """
    secrets = _decrypt_vault(cx, env)
    token = str(secrets.get("TELEGRAM_BOT_TOKEN", "") or "")
    chat_id = str(secrets.get("TELEGRAM_CHAT_ID", "") or "")
    return token, chat_id


def _send_telegram_audit(token: str, chat_id: str, msg: str) -> None:
    """Post an audit message directly to the Telegram Bot API.

    Silent no-op if token or chat_id are empty. Does NOT depend on
    rebuild.sh internals or systemd env inheritance.
    """
    if not token or not chat_id:
        return
    try:
        subprocess.run(
            [
                "curl", "-s", "-o", "/dev/null",
                "-X", "POST",
                f"https://api.telegram.org/bot{token}/sendMessage",
                "--data-urlencode", f"chat_id={chat_id}",
                "--data-urlencode", f"text={msg}",
                "--data-urlencode", "parse_mode=HTML",
            ],
            check=False,
            timeout=10,
        )
    except Exception:
        pass  # audit failure is non-fatal


# ---------------------------------------------------------------------------
# Shared ad-hoc output parser (extracted from _fetch_rig_state)
# ---------------------------------------------------------------------------

def _parse_adhoc_output(raw: str) -> str:
    """Strip ANSI codes and the ansible ad-hoc "host | STATUS | rc=N >>" prefix.

    Returns the payload text (everything after the header line).
    Mirrors the parsing pattern in ops._fetch_rig_state but extracted as a
    shared helper so both callers stay DRY.
    """
    # Strip ANSI escape codes
    clean = re.sub(r"\x1b\[[0-9;]*m", "", raw)
    lines = [l.strip() for l in clean.splitlines()]
    # Drop the first "host | SUCCESS | rc=0 >>" header line if present
    if lines and re.match(r"^\S.*\|\s*(SUCCESS|CHANGED|FAILED|UNREACHABLE)\s*\|", lines[0]):
        lines = lines[1:]
    return "\n".join(lines).strip()


# ---------------------------------------------------------------------------
# Multi-region host resolution
# ---------------------------------------------------------------------------

def _get_region_hosts(cx: Context, env: str = "production") -> dict[str, list[str]]:
    """Return {region_name: [hosts]} for the child groups of ``env``."""
    inventory = secrets_check.inventory_for(cx.fleet_root, env)
    if inventory is None:
        return {}
    hosts, children = secrets_check.read_inventory(inventory)
    regions: dict[str, list[str]] = {}
    for region in children.get(env, []):
        found = [
            h for group in secrets_check.group_tree(children, region) for h in hosts.get(group, [])
        ]
        if found:
            regions[region] = list(dict.fromkeys(found))
    return regions


def _get_regions(cx: Context, env: str = "production") -> dict[str, str]:
    """Return {region_name: first host}: the host that ``build status`` reads."""
    return {region: hosts[0] for region, hosts in _get_region_hosts(cx, env).items()}


def _is_multi_region(cx: Context, env: str = "production") -> bool:
    return bool(_get_region_hosts(cx, env))


# ---------------------------------------------------------------------------
# Core data fetcher  (pure, testable — no rendering)
# ---------------------------------------------------------------------------

def _fetch_single_state(
    env: str,
    stack_name: str,
    service: str,
    bay_dir: Path,
    limit: str | None,
) -> dict | None:
    """Read a single service's raw state JSON from the target host.

    Returns None if the file is missing, unreadable, or parse fails. Used by
    --keep-history to preserve the prior last_failure block across reset.
    """
    from bay_cli.commands.ops import _run_on_host

    state_file = f"/opt/{stack_name}/state/{service}.json"
    cmd = (
        f"python3 -c \""
        f"import os, json; "
        f"p='{state_file}'; "
        f"print(json.dumps(json.load(open(p))) if os.path.isfile(p) else '')\""
    )
    try:
        result = _run_on_host(
            env, cmd, bay_dir=bay_dir, capture=True, check=False, limit=limit,
        )
        raw = result.stdout.strip() if result.stdout else ""
    except Exception:
        return None
    payload = _parse_adhoc_output(raw)
    if not payload:
        return None
    try:
        return json.loads(payload)
    except (json.JSONDecodeError, ValueError):
        return None


def _note_problem(problems: list[str] | None, where: str, detail: str) -> None:
    if problems is not None:
        problems.append(f"cannot read the build state of {where}: {detail[:500]}")


def _fetch_build_states(
    env: str,
    stack_name: str,
    bay_dir: Path,
    limit: str | None,
    problems: list[str] | None = None,
) -> list[dict]:
    """Fetch CB state JSON files from the target host(s).

    Returns a list of dicts, one per service state file found. An empty list
    also means that the host could not be read; ``problems``, when given, gets
    one line that says so.
    A file that is not valid JSON gives {"service", "invalid": True, "region"}.
    Every other dict has keys:
        service, cb_state, consecutive_failures, opened_at,
        last_sha, last_stage, last_reason, last_at,
        last_blocked_alert_at, region (may be None), raw
    """
    from bay_cli.commands.ops import _run_on_host

    state_dir = f"/opt/{stack_name}/state"
    # The box sends each file as TEXT. The CLI parses it, so one file that is
    # not valid JSON is named instead of failing the whole listing.
    cmd = (
        f"python3 -c \""
        f"import os, json; "
        f"d='{state_dir}'; "
        f"files=[f for f in (os.listdir(d) if os.path.isdir(d) else []) if f.endswith('.json')]; "
        f"out={{}}; "
        f"[out.update({{f[:-5]: open(os.path.join(d,f)).read()}}) for f in files]; "
        f"print(json.dumps(out))\""
    )

    try:
        result = _run_on_host(
            env,
            cmd,
            bay_dir=bay_dir,
            capture=True,
            check=False,
            limit=limit,
        )
        raw = result.stdout.strip() if result.stdout else ""
    except Exception as exc:
        _note_problem(problems, limit or env, str(exc))
        return []

    payload = _parse_adhoc_output(raw)
    if not payload:
        _note_problem(problems, limit or env, "no answer")
        return []

    try:
        data = json.loads(payload)
    except (json.JSONDecodeError, ValueError):
        _note_problem(problems, limit or env, payload)
        return []

    if not isinstance(data, dict):
        _note_problem(problems, limit or env, "unexpected answer")
        return []

    states: list[dict] = []
    for svc, state in sorted(data.items()):
        if isinstance(state, str):
            try:
                state = json.loads(state)
            except (json.JSONDecodeError, ValueError):
                state = None
            if not isinstance(state, dict):
                states.append({"service": svc, "invalid": True, "region": None})
                continue
        if not isinstance(state, dict):
            continue
        failures = state.get("consecutive_failures", state.get("failures", 0))
        opened_at = state.get("opened_at")
        cb_open = opened_at is not None
        last_f = state.get("last_failure") or {}
        if not isinstance(last_f, dict):
            last_f = {"at": str(last_f)}
        alerts = state.get("alerts") or {}
        states.append({
            "service": svc,
            "cb_state": "OPEN" if cb_open else "closed",
            "consecutive_failures": failures,
            "opened_at": opened_at or "",
            "last_sha": (last_f.get("sha") or "")[:8],
            "last_stage": last_f.get("stage") or "",
            "last_reason": last_f.get("reason") or "",
            "last_at": last_f.get("at") or "",
            "last_blocked_alert_at": alerts.get("last_blocked_alert_at") or "",
            "region": None,  # populated by caller for multi-region
            "raw": state,
        })
    return states


# ---------------------------------------------------------------------------
# Table renderer  (display only — no I/O)
# ---------------------------------------------------------------------------

_REASON_MAX = 60


def _truncate(s: str, n: int = _REASON_MAX) -> str:
    if len(s) <= n:
        return s
    return s[: n - 1] + "\u2026"


def _render_status_table(
    states: list[dict],
    *,
    multi_region: bool = False,
    verbose: bool = False,
) -> Table:
    """Build a Rich Table from a list of CB state dicts."""
    cols = []
    if multi_region:
        cols.append("Region")
    cols += ["Service", "CB State", "Failures", "Opened At", "Last SHA", "Last Stage", "Last Reason", "Last At"]
    if verbose:
        cols.append("Last Blocked Alert")

    table = Table(show_header=True, header_style="bold")
    for col in cols:
        table.add_column(col)

    for s in states:
        cb_style = "bold red" if s["cb_state"] == "OPEN" else "green"
        row = []
        if multi_region:
            row.append(s.get("region") or "")
        row += [
            s["service"],
            f"[{cb_style}]{s['cb_state']}[/{cb_style}]",
            str(s["consecutive_failures"]),
            s["opened_at"] or "\u2014",
            s["last_sha"] or "\u2014",
            s["last_stage"] or "\u2014",
            _truncate(s["last_reason"]) if s["last_reason"] else "\u2014",
            s["last_at"] or "\u2014",
        ]
        if verbose:
            row.append(s["last_blocked_alert_at"] or "\u2014")
        table.add_row(*row)

    return table


# ---------------------------------------------------------------------------
# `bay build status` command
# ---------------------------------------------------------------------------

@app.command()
def status(
    ctx: typer.Context,
    env: str = typer.Option("production", "--env", "-e", help="Target environment."),
    region: Optional[str] = typer.Option(None, "--region", "-r", help="Filter to a specific region."),
    service: Optional[str] = typer.Option(None, "--service", "-s", help="Show full state for one service."),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show last_blocked_alert_at column."),
    as_json: Annotated[bool, typer.Option("--json", help="Print one JSON document.")] = False,
) -> None:
    """Show circuit breaker state for all services on the target host(s).

    The breaker opens after git_deploy_cb_max_failures consecutive build
    failures (default 5). While OPEN, rebuild.sh silently ignores pushes —
    the webhook still logs "triggered N services", so the webhook looks
    healthy while the service is stuck. This command is how you see it.

    With --json, exit 1 means that a host could not be read (see "errors").

    Examples:

        bay build status
        bay build status --service myapp
        bay build status --region na --verbose
        bay build status --json
    """
    from bay_cli.commands.ops import (
        _read_stack_name,
        _validate_env,
        resolve_region_limit,
    )

    cx = context_from(ctx)
    bay_dir, root = cx.framework_root, cx.fleet_root

    _validate_env(env, root)

    limit = resolve_region_limit(cx, env, region)  # unknown region: stop here
    stack_name = _read_stack_name(root)
    multi = _is_multi_region(cx, env)
    regions = _get_regions(cx, env) if multi else {}

    json_out = console.want_json(as_json)
    problems: list[str] = []
    # Only the JSON form reports them. The text form stays as it was.
    extra = {"problems": problems} if json_out else {}
    all_states: list[dict] = []

    if multi and regions:
        target_regions = {region: regions.get(region, region)} if region else regions
        for rname, rhost in sorted(target_regions.items()):
            states = _fetch_build_states(env, stack_name, bay_dir, rhost, **extra)
            for s in states:
                s["region"] = rname
            all_states.extend(states)
    else:
        all_states = _fetch_build_states(env, stack_name, bay_dir, limit, **extra)

    if json_out:
        shown = [s for s in all_states if not service or s["service"] == service]
        # `raw` repeats the other fields, so it is only there for one service.
        typer.echo(json.dumps({
            "ok": not problems,
            "env": env,
            "states": [
                s if service else {k: v for k, v in s.items() if k != "raw"} for s in shown
            ],
            "errors": problems,
        }, indent=2))
        if problems:
            raise typer.Exit(code=1)
        return

    invalid = [s for s in all_states if s.get("invalid")]
    all_states = [s for s in all_states if not s.get("invalid")]
    for s in invalid:
        if service and s["service"] != service:
            continue
        where = f" on region {s['region']}" if s.get("region") else ""
        console.warning(
            f"the state file of {s['service']}{where} is not valid JSON; "
            f"run `bay build reset {s['service']} --env {env}` "
            "or wait for the next build to rewrite it"
        )

    if not all_states:
        if not invalid:
            console.info("No build state found")
        return

    # --service: dump full state block
    if service:
        matches = [s for s in all_states if s["service"] == service]
        if not matches:
            if any(s["service"] == service for s in invalid):
                return
            console.warning(f"No state found for service '{service}'")
            return
        for s in matches:
            console.console.print(json.dumps(s["raw"], indent=2))
        return

    table = _render_status_table(all_states, multi_region=multi, verbose=verbose)
    console.console.print(table)


# ---------------------------------------------------------------------------
# Reset: the command that writes the state file on the box
# ---------------------------------------------------------------------------

def _reset_write_command(state_dir: str, svc: str, state: dict) -> str:
    """Build the shell command that writes <state_dir>/<svc>.json on the box.

    The command runs through a remote shell (ansible ad-hoc `shell`). The JSON
    travels as base64 (letters, digits, + / =), so no shell can eat a quote
    inside it. The command holds no double quote except the two that wrap the
    Python code.

    File owner, group and mode follow rebuild.sh (`_write_state`): the file
    belongs to the owner and group of the state directory (the app user and
    the build group, set by the git_deploy role) and has mode 0664. The ad-hoc
    run is root, so a plain write would leave a root-owned file that the build
    group cannot write. rebuild.sh could still replace it (it needs write on
    the directory, not on the file), but the re-group task of the next deploy
    would change it. The write is atomic: temp file, then rename. The command
    does not create the directory: a missing directory means the box has no
    build setup, and a root-owned directory would lock rebuild.sh out.
    """
    payload = base64.b64encode(json.dumps(state).encode()).decode()
    return (
        "python3 -c \""
        "import base64, os, tempfile; "
        f"d = '{state_dir}'; "
        "st = os.stat(d); "
        f"dst = os.path.join(d, '{svc}.json'); "
        "fd, tmp = tempfile.mkstemp(dir=d); "
        f"os.write(fd, base64.b64decode('{payload}')); "
        "os.close(fd); "
        "os.chown(tmp, st.st_uid, st.st_gid); "
        "os.chmod(tmp, 0o664); "
        "os.rename(tmp, dst)\""
    )


# ---------------------------------------------------------------------------
# `bay build reset` command
# ---------------------------------------------------------------------------

@app.command()
def reset(
    ctx: typer.Context,
    service: Optional[str] = typer.Argument(None, help="Service to reset. Omit with --all to reset all."),
    env: str = typer.Option("production", "--env", "-e", help="Target environment."),
    region: Optional[str] = typer.Option(None, "--region", "-r", help="Target a specific region."),
    all_services: bool = typer.Option(False, "--all", help="Reset all services on the target host(s)."),
    force: bool = typer.Option(False, "--force", "-f", help="Skip confirmation prompt."),
    keep_history: bool = typer.Option(
        False,
        "--keep-history",
        help="Preserve the last_failure block (SHA/stage/timestamp) when resetting — useful for post-incident review.",
    ),
    as_json: Annotated[bool, typer.Option("--json", help="Print one JSON document.")] = False,
) -> None:
    """Reset the build circuit breaker after fixing the underlying issue.

    Writes a clean state file on the host and sends a Telegram audit
    message. In multi-region setups it writes every host of the region, and
    omitting --region resets on EVERY region. A reset that fails does not stop
    the others; the command then exits 1. After the reset, push again or touch the trigger file
    (/opt/<stack>/triggers/<svc>.trigger) to re-fire the build.

    Examples:

        bay build reset myapp
        bay build reset myapp --keep-history
        bay build reset myapp --region na
        bay build reset --all --force
    """
    from bay_cli.commands.ops import (
        _all_service_names,
        _read_stack_name,
        _run_on_host,
        _validate_env,
        _validate_service_name,
        resolve_region_limit,
    )

    cx = context_from(ctx)
    bay_dir, root = cx.framework_root, cx.fleet_root

    _validate_env(env, root)

    if not service and not all_services:
        raise BayError("Specify a service name or pass --all")
    if service and all_services:
        raise BayError("Cannot pass both a service name and --all")

    limit = resolve_region_limit(cx, env, region)  # unknown region: stop here
    stack_name = _read_stack_name(root)
    multi = _is_multi_region(cx, env)
    region_hosts = _get_region_hosts(cx, env) if multi else {}

    # Resolve target hosts: (region, --limit). ("", None) is the whole env.
    targets: list[tuple[str, str | None]] = [("", limit)]
    if region_hosts:
        names = [region] if region else sorted(region_hosts)
        targets = [(name, host) for name in names for host in region_hosts.get(name, [name])]

    # Resolve services to reset
    if all_services:
        services_to_reset = _all_service_names(root)
    else:
        _validate_service_name(service, root)  # type: ignore[arg-type]
        services_to_reset = [service]  # type: ignore[list-item]

    if not services_to_reset:
        console.warning("No services found")
        return

    # Build host display for confirmation
    host_display = ", ".join(
        f"{rname} ({rhost})" if rname else (rhost or env) for rname, rhost in targets
    )

    n = len(services_to_reset)
    svc_label = services_to_reset[0] if n == 1 else f"{n} services"

    # Confirmation prompt
    if not force and not console.is_yes_mode():
        console.console.print()
        console.console.print(
            f"  This will reset CB for [bold]{svc_label}[/bold] on [bold]{host_display}[/bold]."
        )
        console.console.print(
            "  This clears consecutive failures and allows new builds."
        )
        console.console.print(
            "  A Telegram audit message will be sent."
        )
        console.console.print()
        typer.confirm(f"Reset CB for {svc_label} on {host_display}?", abort=True)

    # Clean schema-v1 state: the same document as _clean_state_json in
    # rebuild.sh.j2 (last_failure is null, not a block of empty strings).
    clean_state = {
        "version": 1,
        "consecutive_failures": 0,
        "opened_at": None,
        "last_failure": None,
        "alerts": {
            "opened_sent": False,
            "last_blocked_alert_at": None,
        },
    }
    state_dir = f"/opt/{stack_name}/state"

    # Read Telegram credentials once (non-fatal if unavailable)
    token, chat_id = _read_telegram_creds(cx, env)

    json_out = console.want_json(as_json)
    done: list[dict] = []
    failed: list[dict] = []
    for rname, rhost in targets:
        for svc in services_to_reset:
            entry = {"region": rname or None, "host": rhost, "service": svc}
            svc_state = clean_state
            if keep_history:
                existing = _fetch_single_state(env, stack_name, svc, bay_dir, rhost)
                if existing and existing.get("last_failure"):
                    svc_state = {**clean_state, "last_failure": existing["last_failure"]}
            cmd = _reset_write_command(state_dir, svc, svc_state)
            try:
                _run_on_host(
                    env,
                    cmd,
                    bay_dir=bay_dir,
                    capture=True,
                    limit=rhost,
                )
            except Exception as exc:
                failed.append(entry)
                if not json_out:
                    where = f" on {rhost}" if rhost else ""
                    console.error(f"Reset failed for {svc}{where}: {exc}")
                continue
            done.append(entry)

            # Telegram audit
            host_label = f"{rname} ({rhost})" if rname else (rhost or env)
            history_note = " (last_failure preserved)" if keep_history else ""
            audit_msg = (
                f"CB reset for <b>{svc}</b> by operator on {host_label}{history_note}\n"
                f"Consecutive failures cleared. New builds are now allowed."
            )
            _send_telegram_audit(token, chat_id, audit_msg)

            if not json_out:
                console.success(f"CB reset: {svc}" + (f" [{rname} {rhost}]" if rname else ""))

    if json_out:
        typer.echo(json.dumps(
            {"ok": not failed, "env": env, "reset": done, "failed": failed}, indent=2
        ))
    if failed:
        raise typer.Exit(code=1)
