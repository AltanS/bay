"""Bay v3 CLI sub-applications: ``bay v3``, ``bay dev``, ``bay preview``, and ``bay mcp``.

Top-level imports are intentionally minimal so mounting these Typer apps on
``bay_cli.cli`` adds negligible import-time overhead and never pulls in
``requests``, ``ruamel.yaml``, or ``cryptography`` on ``bay --help``.
"""
from __future__ import annotations

import json
import os
import sys
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer

from bay_cli import console
from bay_cli.errors import BayError

v3_app = typer.Typer(
    name="v3",
    help=(
        "Bay v3 direct-to-box control plane "
        "(plan, up, status, rollback, forensics, keys, acl, top)."
    ),
    no_args_is_help=True,
)
keys_app = typer.Typer(
    name="keys",
    help="Manage Bay v3 Ed25519 fleet signing keys and per-box X25519 encryption keypairs.",
    no_args_is_help=True,
)
acl_app = typer.Typer(
    name="acl",
    help="Compile and bidirectionally audit declarative Headscale ACL policies.",
    no_args_is_help=True,
)
preview_app = typer.Typer(
    name="preview",
    help="Create and tear down ephemeral PR preview environments.",
    no_args_is_help=True,
)

v3_app.add_typer(keys_app, name="keys")
v3_app.add_typer(acl_app, name="acl")

_FleetOpt = Annotated[
    Path | None,
    typer.Option("--fleet", help="Fleet directory containing bay.fleet.toml."),
]
_JsonOpt = Annotated[
    bool,
    typer.Option("--json", help="Emit structured JSON output."),
]
_BoxOpt = Annotated[
    str | None,
    typer.Option("--box", "-b", help="Restrict operation to a single box."),
]
_ProjectOpt = Annotated[
    str | None,
    typer.Option("--project", "-p", help="Restrict operation to a single project."),
]


def _resolve_fleet_dir(ctx: typer.Context, fleet: Path | None) -> Path:
    if fleet is not None:
        return fleet.expanduser().resolve()
    root_obj = ctx.find_root().obj
    if root_obj is not None:
        root_fleet = getattr(root_obj, "fleet", None)
        if isinstance(root_fleet, Path):
            return root_fleet.expanduser().resolve()
    env_fleet = os.environ.get("BAY_FLEET")
    if env_fleet:
        return Path(env_fleet).expanduser().resolve()
    cwd = Path.cwd()
    for candidate in (cwd, *cwd.parents):
        if (candidate / "bay.fleet.toml").is_file():
            return candidate
    return cwd


def _emit_json(payload: dict[str, Any]) -> None:
    typer.echo(json.dumps(payload, indent=2, sort_keys=True, default=str))


def _warn_bayd_down(boxes: dict[str, Any]) -> None:
    """Name each box that answered over SSH because its bayd is down (P1-51)."""
    for name, answer in boxes.items():
        if answer.get("bayd_reachable") is False:
            detail = f": {answer['bayd_error']}" if answer.get("bayd_error") else ""
            console.warning(f"{name}: bayd does not answer, this status came over SSH{detail}")


def _emit_ndjson_event(event: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(event, sort_keys=True, default=str) + "\n")
    sys.stdout.flush()


# ── bay v3 plan / up / status / top / rollback / forensics ──────────────────


@v3_app.command("plan")
def v3_plan(
    ctx: typer.Context,
    env: Annotated[str, typer.Argument(help="Target environment (e.g. prod).")],
    fleet: _FleetOpt = None,
    box: _BoxOpt = None,
    project: _ProjectOpt = None,
    remove_orphans: Annotated[
        bool,
        typer.Option("--remove-orphans", help="Include removal of orphaned managed containers."),
    ] = False,
    as_json: _JsonOpt = False,
) -> None:
    """Fan out `/v1/plan` directly across boxes and evaluate PolicySpec guardrails."""
    from bay_cli.v3_control import direct_plan

    fleet_dir = _resolve_fleet_dir(ctx, fleet)
    result = direct_plan(
        fleet_dir,
        env,
        box=box,
        project=project,
        remove_orphans=remove_orphans,
    )
    if console.want_json(as_json):
        _emit_json(result)
    else:
        pol = result["policy_evaluation"]
        console.header(f"Bay v3 Plan — {result['fleet_name']} ({env})")
        for bname, bres in result["boxes"].items():
            if not bres.get("ok"):
                console.error(f"{bname}: {bres.get('error', 'plan failed')}")
            else:
                console.info(f"{bname}: summary={bres.get('summary', {})}")
        console.info(
            f"Policy: risk={pol['risk']} blast_radius={pol['blast_radius']} "
            f"auto_approvable={pol['auto_approvable']}"
        )
        for reason in pol.get("reasons", ()):
            console.warning(reason)
        for text in result.get("warnings", ()):
            console.warning(text)
        if result.get("apply_refusals"):
            console.error(f"`bay v3 up {env}` refuses this plan, see the warnings above")
        else:
            for action in result.get("next_actions", ()):
                console.info(f"Next: {' '.join(action['argv'])}")

    if not result["ok"]:
        raise typer.Exit(code=1)
    if result["policy_evaluation"]["requires_human_approval"]:
        raise typer.Exit(code=10)


def _failed_plans(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The boxes whose plan stopped an apply."""
    boxes = (result.get("plan") or {}).get("boxes") or {}
    return {name: answer for name, answer in boxes.items() if not answer.get("ok")}


@v3_app.command("up")
def v3_up(
    ctx: typer.Context,
    env: Annotated[str, typer.Argument(help="Target environment (e.g. prod).")],
    fleet: _FleetOpt = None,
    box: _BoxOpt = None,
    project: _ProjectOpt = None,
    remove_orphans: Annotated[
        bool,
        typer.Option("--remove-orphans", help="Remove orphaned managed containers."),
    ] = False,
    approval_token: Annotated[
        str | None,
        typer.Option(
            "--approval-token",
            help="Approval digest or signed approval record token for policy-gated plans.",
        ),
    ] = None,
    stream: Annotated[
        bool,
        typer.Option("--stream", help="Stream NDJSON progress events directly from bayd."),
    ] = False,
    as_json: _JsonOpt = False,
) -> None:
    """Sign manifests, seal per-box secrets, and push directly to `bayd`."""
    from bay_cli.v3_control import direct_up

    fleet_dir = _resolve_fleet_dir(ctx, fleet)
    cb = _emit_ndjson_event if stream else None
    result = direct_up(
        fleet_dir,
        env,
        box=box,
        project=project,
        remove_orphans=remove_orphans,
        approval_token=approval_token,
        stream_cb=cb,
    )
    if stream:
        _emit_ndjson_event({"event": "final", "data": result})
    elif console.want_json(as_json):
        _emit_json(result)
    else:
        if result.get("policy_refused"):
            console.error(str(result.get("error", "refused by policy")))
            for action in result.get("next_actions", ()):
                console.info(f"Approve: {' '.join(action['argv'])}")
        elif result.get("refused"):
            console.error("Apply refused, nothing was changed")
            for text in result.get("refusals", ()):
                console.error(text)
            for action in result.get("next_actions", ()):
                console.info(f"Next: {' '.join(action['argv'])}")
        else:
            console.header(f"Bay v3 Apply — {result['fleet_name']} ({env})")
            if result.get("error"):
                console.error(str(result["error"]))
            for bname, bres in _failed_plans(result).items():
                console.error(f"{bname}: {bres.get('error', 'plan failed')}")
            for bname, bres in result.get("boxes", {}).items():
                if bres.get("ok"):
                    console.success(f"{bname}: applied (changed={bres.get('changed', False)})")
                else:
                    console.error(f"{bname}: {bres.get('error', 'apply failed')}")
            for bundle in result.get("forensics", ()):
                console.warning(
                    f"Forensic captured on {bundle.get('box')}: {bundle.get('bundle_id')} "
                    f"({bundle.get('container_name')}: {bundle.get('reason')})"
                )

    if result.get("policy_refused"):
        raise typer.Exit(code=10)
    if not result.get("ok"):
        raise typer.Exit(code=1)


@v3_app.command("status")
def v3_status(
    ctx: typer.Context,
    env: Annotated[str, typer.Argument(help="Target environment (e.g. prod).")],
    fleet: _FleetOpt = None,
    box: _BoxOpt = None,
    as_json: _JsonOpt = False,
) -> None:
    """Fetch parallel live `/v1/status` and `/metrics` across boxes."""
    from bay_cli.v3_control import direct_status

    fleet_dir = _resolve_fleet_dir(ctx, fleet)
    result = direct_status(fleet_dir, env, box=box)
    if console.want_json(as_json):
        _emit_json(result)
    else:
        summ = result["summary"]
        console.header(f"Bay v3 Status — {result['fleet_name']} ({env})")
        console.info(
            f"Boxes: {summ['boxes_healthy']}/{summ['boxes_total']} healthy | "
            f"Containers: {summ['containers_running']}/{summ['containers_total']} running "
            f"(unhealthy={summ['containers_unhealthy']}, drifted={summ['containers_drifted']})"
        )
        for bname, bst in result["boxes"].items():
            if not bst.get("ok"):
                console.error(f"{bname}: {bst.get('error', 'unreachable')}")
            else:
                ver = bst.get("bayd_version") or "ssh-bridge"
                cnt = len(bst.get("containers") or {})
                console.success(f"{bname}: bayd={ver} containers={cnt}")
        _warn_bayd_down(result["boxes"])
    if not result["ok"]:
        raise typer.Exit(code=1)


@v3_app.command("top")
def v3_top(
    ctx: typer.Context,
    env: Annotated[str, typer.Argument(help="Target environment (e.g. prod).")],
    fleet: _FleetOpt = None,
    box: _BoxOpt = None,
    as_json: _JsonOpt = False,
) -> None:
    """Live fleet health & Prometheus metrics dashboard across boxes."""
    from bay_cli.v3_control import direct_status

    fleet_dir = _resolve_fleet_dir(ctx, fleet)
    result = direct_status(fleet_dir, env, box=box)
    if console.want_json(as_json):
        _emit_json(result)
    else:
        from rich.table import Table

        table = Table(title=f"Bay v3 Top — {result['fleet_name']} ({env})")
        table.add_column("Box", style="bold")
        table.add_column("State")
        table.add_column("bayd")
        table.add_column("Containers")
        table.add_column("Metrics")
        for bname, bst in result["boxes"].items():
            ok_label = "[green]healthy[/green]" if bst.get("ok") else "[red]down[/red]"
            ver = str(bst.get("bayd_version") or "-")
            containers = bst.get("containers") or {}
            running = sum(
                1
                for c in containers.values()
                if isinstance(c, dict) and c.get("status") == "running"
            )
            metrics = bst.get("metrics") or {}
            table.add_row(
                bname,
                ok_label,
                ver,
                f"{running}/{len(containers)}",
                f"{len(metrics)} series",
            )
        console.console.print(table)
        _warn_bayd_down(result["boxes"])
    if not result["ok"]:
        raise typer.Exit(code=1)


@v3_app.command("rollback")
def v3_rollback(
    ctx: typer.Context,
    env: Annotated[str, typer.Argument(help="Target environment (e.g. prod).")],
    fleet: _FleetOpt = None,
    box: _BoxOpt = None,
    as_json: _JsonOpt = False,
) -> None:
    """Roll back boxes in `env` to their previous healthy manifest."""
    from bay_cli.v3_control import direct_rollback

    fleet_dir = _resolve_fleet_dir(ctx, fleet)
    result = direct_rollback(fleet_dir, env, box=box)
    if console.want_json(as_json):
        _emit_json(result)
    else:
        console.header(f"Bay v3 Rollback — {result['fleet_name']} ({env})")
        for bname, bres in result["boxes"].items():
            if bres.get("ok"):
                console.success(f"{bname}: rolled back to {bres.get('rolled_back_to')}")
            else:
                console.error(f"{bname}: {bres.get('error', 'rollback failed')}")
    if not result["ok"]:
        raise typer.Exit(code=1)


@v3_app.command("forensics")
def v3_forensics(
    ctx: typer.Context,
    env: Annotated[str, typer.Argument(help="Target environment (e.g. prod).")],
    fleet: _FleetOpt = None,
    box: _BoxOpt = None,
    bundle_id: Annotated[
        str | None,
        typer.Option("--id", help="Inspect a specific forensic bundle ID."),
    ] = None,
    as_json: _JsonOpt = False,
) -> None:
    """List or inspect crash forensic bundles captured by `bayd`."""
    from bay_cli.v3_control import direct_forensics

    fleet_dir = _resolve_fleet_dir(ctx, fleet)
    result = direct_forensics(fleet_dir, env, box=box, bundle_id=bundle_id)
    if console.want_json(as_json):
        _emit_json(result)
    else:
        if bundle_id:
            if result.get("ok"):
                fb = result["forensic"]
                console.header(f"Forensic Bundle {fb.get('bundle_id')} ({result.get('box')})")
                console.info(
                    f"Container: {fb.get('container_name')} | Exit: {fb.get('exit_code')} | "
                    f"OOM: {fb.get('oom_killed')} | Reason: {fb.get('reason')}"
                )
                if fb.get("log_tail"):
                    typer.echo(fb["log_tail"])
            else:
                console.error(str(result.get("error", "forensic not found")))
        else:
            console.header(f"Forensic Bundles ({env})")
            for item in result.get("forensics", ()):
                console.info(
                    f"[{item.get('box')}] {item.get('bundle_id')} "
                    f"{item.get('container_name')}: {item.get('reason')}"
                )
            for bname, message in (result.get("errors") or {}).items():
                console.error(f"{bname}: {message}")
    if not result.get("ok"):
        raise typer.Exit(code=1)


# ── bay v3 keys init / rotate ───────────────────────────────────────────────


@keys_app.command("init")
def v3_keys_init(
    ctx: typer.Context,
    fleet: _FleetOpt = None,
    boxes: Annotated[
        list[str] | None,
        typer.Option("--box", "-b", help="Box name(s) to generate X25519 keys for (repeatable)."),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Regenerate existing signing and box keys."),
    ] = False,
    as_json: _JsonOpt = False,
) -> None:
    """Generate Ed25519 fleet signing keys and per-box X25519 keypairs."""
    from bay_cli.v3_control import init_v3_keys

    fleet_dir = _resolve_fleet_dir(ctx, fleet)
    result = init_v3_keys(fleet_dir, boxes=boxes if boxes else None, force=force)
    if console.want_json(as_json):
        _emit_json(result)
    else:
        for text in result["warnings"]:
            console.warning(text)
        if result["changed"]:
            console.success(f"Public keys written to {result['public_keys_path']}")
        else:
            console.info(f"No new keys, {result['public_keys_path']} is unchanged")
        console.info(f"Private keys stored in {result['private_keys_dir']} (mode 0600)")
        console.info(f"Signing key ID: {result['signing_key_id']}")
        console.info(f"Boxes: {', '.join(result['boxes']) or '(none)'}")


@keys_app.command("rotate")
def v3_keys_rotate(
    ctx: typer.Context,
    box: Annotated[str, typer.Argument(help="Target box name.")],
    fleet: _FleetOpt = None,
    secret_name: Annotated[
        str | None,
        typer.Option(
            "--secret-name",
            help="Not supported here: change a named secret with `bay vault edit`.",
        ),
    ] = None,
    window_seconds: Annotated[
        int,
        typer.Option("--window-seconds", help="Dual-window overlap duration in seconds."),
    ] = 3600,
    as_json: _JsonOpt = False,
) -> None:
    """Rotate a box's X25519 keypair."""
    from bay_cli.v3_control import rotate_box_secret

    fleet_dir = _resolve_fleet_dir(ctx, fleet)
    result = rotate_box_secret(
        fleet_dir,
        box,
        secret_name=secret_name,
        window_seconds=window_seconds,
    )
    if console.want_json(as_json):
        _emit_json(result)
    elif result["ok"]:
        console.success(f"Rotated {result['mode']} for box {box}")
    else:
        console.error(result["error"])
        console.info(result["hint"])
    if not result["ok"]:
        raise typer.Exit(code=1)


@keys_app.command("add-signer")
def v3_keys_add_signer(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Signer name (e.g. operator hostname or 'ci').")],
    pub: Annotated[
        str | None,
        typer.Option("--pub", help="Base64-encoded Ed25519 public key for the signer."),
    ] = None,
    generate: Annotated[
        bool,
        typer.Option(
            "--generate",
            help="Generate a new Ed25519 keypair under .bay-keys/signers/<name>.ed25519.key.",
        ),
    ] = False,
    fleet: _FleetOpt = None,
    as_json: _JsonOpt = False,
) -> None:
    """Authorize an operator Ed25519 signer key in bay.v3.keys.json."""
    from bay_cli.errors import BayError
    from bay_cli.v3_control import add_signer_key

    fleet_dir = _resolve_fleet_dir(ctx, fleet)
    try:
        result = add_signer_key(fleet_dir, name, public_key_b64=pub, generate=generate)
    except BayError as exc:
        if console.want_json(as_json):
            _emit_json({"ok": False, "error": str(exc)})
        else:
            console.error(str(exc))
        raise typer.Exit(code=exc.exit_code) from exc

    if console.want_json(as_json):
        _emit_json(result)
    else:
        console.success(f"Authorized signer '{result['signer']}' in {result['public_keys_path']}")
        if result.get("private_key_path"):
            console.info(f"Private key written to {result['private_key_path']} (mode 0600)")
        console.info(f"Public key: {result['public_key_b64']}")


@keys_app.command("revoke-signer")
def v3_keys_revoke_signer(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Signer name to revoke from authorized_signers.")],
    fleet: _FleetOpt = None,
    as_json: _JsonOpt = False,
) -> None:
    """Revoke an authorized operator Ed25519 signer key from bay.v3.keys.json."""
    from bay_cli.errors import BayError
    from bay_cli.v3_control import revoke_signer_key

    fleet_dir = _resolve_fleet_dir(ctx, fleet)
    try:
        result = revoke_signer_key(fleet_dir, name)
    except BayError as exc:
        if console.want_json(as_json):
            _emit_json({"ok": False, "error": str(exc)})
        else:
            console.error(str(exc))
        raise typer.Exit(code=exc.exit_code) from exc

    if console.want_json(as_json):
        _emit_json(result)
    else:
        console.success(
            f"Revoked signer '{result['revoked_signer']}' from {result['public_keys_path']}"
        )
        remaining = ", ".join(result.get("remaining_signers") or ()) or "(none)"
        console.info(f"Remaining signers: {remaining}")


@keys_app.command("list")
def v3_keys_list(
    ctx: typer.Context,
    fleet: _FleetOpt = None,
    as_json: _JsonOpt = False,
) -> None:
    """List authorized Ed25519 operator signers and legacy signing key status."""
    from bay_cli.v3_control import list_signer_keys

    fleet_dir = _resolve_fleet_dir(ctx, fleet)
    result = list_signer_keys(fleet_dir)
    if console.want_json(as_json):
        _emit_json(result)
    else:
        console.header(f"Authorized Signers — {result['fleet_dir']}")
        signers = result.get("signers") or ()
        if not signers:
            console.info("No per-operator authorized_signers configured.")
        for entry in signers:
            local_tag = " [local private key]" if entry.get("has_local_private_key") else ""
            console.info(f"  {entry['name']}: {entry['public_key_b64']}{local_tag}")
        if result.get("legacy_signing_public_key_b64"):
            kid = result.get("legacy_signing_key_id") or "default"
            console.info(f"Legacy fallback key ({kid}): {result['legacy_signing_public_key_b64']}")


# ── bay v3 acl compile / audit ──────────────────────────────────────────────


@acl_app.command("compile")
def v3_acl_compile(
    ctx: typer.Context,
    fleet: _FleetOpt = None,
    out: Annotated[
        Path | None,
        typer.Option("--out", "-o", help="Optional output path to write compiled HuJSON ACL."),
    ] = None,
    as_json: _JsonOpt = False,
) -> None:
    """Compile a declarative least-privilege Headscale ACL from fleet + projects."""
    from bay_cli.v3_control import compile_fleet_acl

    fleet_dir = _resolve_fleet_dir(ctx, fleet)
    result = compile_fleet_acl(fleet_dir)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(result["policy"], indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        result["output_path"] = str(out)
    if console.want_json(as_json):
        _emit_json(result)
    else:
        typer.echo(json.dumps(result["policy"], indent=2, sort_keys=True))
    if not result["ok"]:
        raise typer.Exit(code=1)


@acl_app.command("audit")
def v3_acl_audit(
    ctx: typer.Context,
    fleet: _FleetOpt = None,
    policy_file: Annotated[
        Path | None,
        typer.Option("--policy", help="Optional Headscale ACL JSON file to audit."),
    ] = None,
    as_json: _JsonOpt = False,
) -> None:
    """Audit Headscale ACL rules bidirectionally for inbound/outbound half-listing bugs."""
    from bay_cli.v3_control import audit_fleet_acl

    fleet_dir = _resolve_fleet_dir(ctx, fleet)
    loaded_policy: dict[str, Any] | None = None
    if policy_file is not None:
        raw = json.loads(policy_file.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise typer.BadParameter("policy file must contain a JSON object")
        loaded_policy = raw
    result = audit_fleet_acl(fleet_dir, policy=loaded_policy)
    if console.want_json(as_json):
        _emit_json(result)
    else:
        if result["ok"]:
            console.success("ACL bidirectional audit clean (0 findings)")
        else:
            console.error(f"ACL bidirectional audit found {len(result['findings'])} issue(s):")
            for finding in result["findings"]:
                console.warning(f"[{finding['kind']}] {finding['detail']}")
    if not result["ok"]:
        raise typer.Exit(code=1)


# ── bay dev ─────────────────────────────────────────────────────────────────


def dev_cmd(
    ctx: typer.Context,
    path: Annotated[
        Path,
        typer.Option("--path", help="Path to bay.toml or project directory."),
    ] = Path("."),
    fleet: _FleetOpt = None,
    write_compose: Annotated[
        bool,
        typer.Option("--write-compose", help="Write compose.bay-dev.yml and .env.bay-dev to disk."),
    ] = False,
    out_dir: Annotated[
        Path | None,
        typer.Option("--out-dir", help="Output directory when --write-compose is set."),
    ] = None,
    as_json: _JsonOpt = False,
) -> None:
    """Render (and optionally write) a local-to-prod docker compose dev twin from bay.toml."""
    from bay_cli.v3_dev import render_dev_compose, write_dev_compose

    fleet_dir = _resolve_fleet_dir(ctx, fleet) if fleet is not None else None
    if write_compose:
        result = write_dev_compose(path, output_dir=out_dir, fleet_dir=fleet_dir)
    else:
        result = render_dev_compose(path, fleet_dir=fleet_dir)

    if console.want_json(as_json):
        _emit_json(result)
    elif write_compose:
        console.success(f"Wrote {result['compose_path']}")
        console.success(f"Wrote {result['env_path']}")
        if result.get("release_command"):
            console.info(
                "Run release command: docker compose -f compose.bay-dev.yml "
                "--profile release run --rm release"
            )
    else:
        typer.echo(result["compose_yaml"], nl=False)


# ── bay preview up / down ───────────────────────────────────────────────────


def _refuse_preview(payload: dict[str, Any], reason: str, as_json: bool) -> NoReturn:
    """Stop a preview command that would change other apps on the box."""
    if console.want_json(as_json):
        _emit_json({**payload, "ok": False, "refused": True, "error": reason})
    else:
        console.error(f"Refused, nothing was changed: {reason}")
    raise typer.Exit(code=1)


@preview_app.command("up")
def preview_up(
    ctx: typer.Context,
    pr_number: Annotated[int, typer.Argument(help="Pull request number.")],
    project: Annotated[str, typer.Option("--project", "-p", help="Project name.")],
    image: Annotated[str, typer.Option("--image", help="Container image for the PR build.")],
    domain: Annotated[
        str,
        typer.Option("--domain", help="Base domain (served at pr-<n>.preview.<domain>)."),
    ],
    fleet: _FleetOpt = None,
    box: _BoxOpt = None,
    env: Annotated[str, typer.Option("--env", help="Target environment name.")] = "preview",
    ttl_hours: Annotated[int, typer.Option("--ttl-hours", help="Auto-teardown TTL in hours.")] = 72,
    apply_live: Annotated[
        bool,
        typer.Option("--apply", help="Push preview manifest directly to bayd."),
    ] = False,
    as_json: _JsonOpt = False,
) -> None:
    """Build (and optionally apply) an isolated ephemeral PR preview manifest."""
    from bay_cli.v3_dev import build_preview_manifest, is_preview_box, preview_domain

    fleet_dir = _resolve_fleet_dir(ctx, fleet)
    manifest = build_preview_manifest(
        fleet_dir,
        project,
        pr_number,
        image,
        domain,
        box_name=box,
        env=env,
        ttl_hours=ttl_hours,
    )
    payload: dict[str, Any] = {
        "ok": True,
        "project": project,
        "pr_number": pr_number,
        "domain": preview_domain(pr_number, domain),
        "box": manifest.box_name,
        "manifest": manifest.to_dict(),
    }
    if apply_live:
        from bay_cli.v3_control import containers_left_out, default_box_client, load_fleet_doc

        fdoc = load_fleet_doc(fleet_dir)
        box_cfg = (fdoc.get("boxes") or {}).get(manifest.box_name, {})
        if not is_preview_box(box_cfg):
            found = f"env = {box_cfg['env']!r}" if box_cfg.get("env") else "no env in this fleet"
            _refuse_preview(
                payload,
                f"box {manifest.box_name} has {found}; --apply sends a preview only to a box "
                'with env = "preview"',
                as_json,
            )
        client = default_box_client(manifest.box_name, box_cfg)
        # bayd takes a manifest as the full box, and this one has one preview in it.
        if others := containers_left_out(client, manifest):
            _refuse_preview(
                payload,
                f"box {manifest.box_name} also runs {', '.join(others)}. This preview would "
                "replace their routes, jobs and rollback state",
                as_json,
            )
        apply_res = client.apply(manifest)
        payload["apply"] = apply_res
        payload["ok"] = bool(apply_res.get("ok", False))
        if not payload["ok"]:
            payload["error"] = str(apply_res.get("error") or "the apply failed")

    if console.want_json(as_json):
        _emit_json(payload)
    elif not payload["ok"]:
        console.error(f"{manifest.box_name}: {payload['error']}")
    else:
        console.success(
            f"Preview manifest ready: https://{payload['domain']} -> box {manifest.box_name} "
            f"(TTL {ttl_hours}h)"
        )
    if not payload["ok"]:
        raise typer.Exit(code=1)


@preview_app.command("down")
def preview_down(
    ctx: typer.Context,
    pr_number: Annotated[int, typer.Argument(help="Pull request number to tear down.")],
    project: Annotated[str, typer.Option("--project", "-p", help="Project name.")],
    domain: Annotated[str, typer.Option("--domain", help="Optional base domain.")] = "",
    fleet: _FleetOpt = None,
    box: _BoxOpt = None,
    env: Annotated[str, typer.Option("--env", help="Target environment name.")] = "preview",
    apply_live: Annotated[
        bool,
        typer.Option("--apply", help="Refused: Bay has no safe teardown of one preview yet."),
    ] = False,
    as_json: _JsonOpt = False,
) -> None:
    """Build the teardown manifest of an ephemeral PR preview, without applying it."""
    from bay_cli.v3_dev import preview_targets_for_teardown, teardown_preview_manifest

    fleet_dir = _resolve_fleet_dir(ctx, fleet)
    manifest = teardown_preview_manifest(
        fleet_dir,
        project,
        pr_number,
        box_name=box,
        env=env,
    )
    targets = preview_targets_for_teardown(project, pr_number, base_domain=domain)
    payload: dict[str, Any] = {
        "ok": True,
        "targets": targets,
        "box": manifest.box_name,
        "manifest": manifest.to_dict(),
    }
    if apply_live:
        # The manifest is empty, and bayd takes it as the full box: an apply would
        # remove every managed container. bayd has no call that removes only one.
        _refuse_preview(
            payload,
            "a safe teardown is not available yet, because this apply would remove every "
            f"container on box {manifest.box_name}. Remove {targets['container']} by hand on "
            f"the box (database {targets['database']})",
            as_json,
        )

    if console.want_json(as_json):
        _emit_json(payload)
    else:
        console.success(
            f"Teardown manifest ready for {targets['container']} (DB {targets['database']})"
        )


# ── bay mcp ─────────────────────────────────────────────────────────────────


class McpModeOption(StrEnum):
    """The choices of ``bay mcp --mode``. The same names as ``bay_cli.mcp.config.McpMode``."""

    knowledge = "knowledge"
    read_only = "read-only"
    deploy = "deploy"


def _named_fleet(ctx: typer.Context, fleet: str | None) -> str | Path | None:
    """``--fleet`` as the operator wrote it, after ``mcp`` or before it."""
    if fleet is not None:
        return fleet
    root_fleet = getattr(ctx.find_root().obj, "fleet", None)
    return root_fleet if isinstance(root_fleet, (str, Path)) else None


def mcp_cmd(
    ctx: typer.Context,
    harness: Annotated[
        str | None,
        typer.Argument(
            help=(
                "Only with --print-config: claude, codex, cursor, gemini, opencode, pi, "
                "windsurf or generic (the default)."
            ),
            show_default=False,
        ),
    ] = None,
    fleet: Annotated[
        str | None,
        typer.Option(
            "--fleet",
            help=(
                "Fleet folder or registered name. Locks the server to this fleet. "
                "Default: BAY_FLEET, else every registered fleet, by name."
            ),
        ),
    ] = None,
    mode: Annotated[
        McpModeOption,
        typer.Option(
            "--mode",
            help=(
                "knowledge: skill and docs. read-only: adds plans, status and logs. "
                "deploy: adds the tools that change boxes."
            ),
        ),
    ] = McpModeOption.read_only,
    log_file: Annotated[
        Path | None,
        typer.Option(
            "--log-file",
            help="Keep the server's own output in this file (mode 0600). Default: discard it.",
        ),
    ] = None,
    print_config: Annotated[
        bool,
        typer.Option(
            "--print-config",
            help="Print the config snippet for HARNESS and exit.",
        ),
    ] = False,
) -> None:
    """Start the Bay Model Context Protocol (MCP) server on stdio, read-only by default.

    An MCP client starts this command; a person only needs --print-config, which
    prints what to put into the client's settings:

        bay mcp --print-config claude
    """
    named = _named_fleet(ctx, fleet)
    if print_config:
        _print_mcp_config(harness or "generic", named, mode)
        return
    if harness is not None:
        raise typer.BadParameter("HARNESS goes with --print-config", param_hint="HARNESS")

    try:
        _serve_mcp(named or os.environ.get("BAY_FLEET"), mode, log_file)
    except BayError as exc:
        # Bay reports errors on stdout, and here that is the protocol pipe.
        typer.echo(f"bay mcp: {exc}" + (f"\nHint: {exc.hint}" if exc.hint else ""), err=True)
        raise typer.Exit(code=exc.exit_code) from exc


def _serve_mcp(pinned: Path | str | None, mode: McpModeOption, log_file: Path | None) -> None:
    import logging

    from bay_cli.mcp.config import McpConfig, capture_runtime_env_secrets, resolve_startup_fleet
    from bay_cli.mcp.server import serve_mcp_stdio
    from bay_cli.mcp.transport import StdioIsolation

    startup = resolve_startup_fleet(pinned) if pinned else None
    config = McpConfig(
        mode=mode.value,
        startup_fleet_dir=startup.path if startup else None,
        startup_fleet_name=startup.name if startup else None,
        log_file=log_file,
        extra_secrets=capture_runtime_env_secrets(),
    )
    try:
        with StdioIsolation(log_file=log_file) as stdio:
            logging.basicConfig(stream=stdio.log_stream, level=logging.INFO)
            finished = serve_mcp_stdio(config, stdin=stdio.proto_in, stdout=stdio.proto_out)
    except KeyboardInterrupt:
        os._exit(130)
    if not finished:
        # A tool ignored its cancel. A normal exit would wait for its thread.
        os._exit(0)


def _print_mcp_config(harness: str, fleet: str | Path | None, mode: McpModeOption) -> None:
    """The snippet on stdout, where to put it on stderr."""
    from bay_cli.mcp.config import registered_fleets
    from bay_cli.mcp.server import CLIENT_FORMATS, render_client_config

    if harness not in CLIENT_FORMATS:
        raise typer.BadParameter(
            f"unknown client {harness!r}; choose one of {', '.join(CLIENT_FORMATS)}",
            param_hint="HARNESS",
        )
    fleet_arg = None
    if fleet is not None:
        # A client starts the server in its own folder, so a relative path would break.
        raw = str(fleet)
        explicit_path = "/" in raw or raw.startswith(("~", "."))
        registered = (not explicit_path) and raw in registered_fleets()
        fleet_arg = raw if registered else str(Path(raw).expanduser().resolve())
    typer.echo(render_client_config(harness, fleet=fleet_arg, mode=mode.value), nl=False)
    client = CLIENT_FORMATS[harness]
    typer.echo(f"# {client.label}: put this in {client.path}", err=True)
    if client.note:
        typer.echo(f"# {client.note}", err=True)
