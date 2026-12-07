"""``bay migrate``: zero-downtime, reversible v2-to-v3 server migration commands."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any

import typer

from bay_cli import console
from bay_cli.context import Context

app = typer.Typer(
    help="Zero-downtime, reversible v2-to-v3 server migration workflow.",
    no_args_is_help=True,
)


def _resolve_fleet_dir(ctx: typer.Context, fleet: Path | None) -> Path:
    if fleet is not None:
        return fleet.expanduser().resolve()
    for candidate_obj in (getattr(ctx, "obj", None), getattr(ctx.find_root(), "obj", None)):
        if isinstance(candidate_obj, Context):
            return candidate_obj.fleet_root
        global_fleet = getattr(candidate_obj, "fleet", None)
        if global_fleet is not None:
            return Path(global_fleet).expanduser().resolve()
        if isinstance(candidate_obj, Mapping) and candidate_obj.get("fleet_root"):
            return Path(str(candidate_obj["fleet_root"])).expanduser().resolve()
    env_fleet = os.environ.get("BAY_FLEET")
    if env_fleet:
        return Path(env_fleet).expanduser().resolve()
    return Path.cwd().resolve()


def _emit_json(payload: Mapping[str, Any]) -> None:
    print(json.dumps(dict(payload), indent=2, sort_keys=True, default=str))


def _fail(message: str, *, as_json: bool, extra: Mapping[str, Any] | None = None) -> None:
    if console.want_json(as_json):
        doc: dict[str, Any] = {"ok": False, "error": message}
        if extra:
            doc.update(extra)
        _emit_json(doc)
    else:
        console.error(message)
    raise typer.Exit(code=1)


@app.command("preflight")
def preflight(
    ctx: typer.Context,
    env: Annotated[
        str, typer.Option("--env", "-e", help="Target environment name.")
    ] = "production",
    box: Annotated[
        list[str] | None,
        typer.Option("--box", "-b", help="Limit preflight to one or more box names."),
    ] = None,
    fleet: Annotated[
        Path | None,
        typer.Option("--fleet", help="Path to fleet repository root."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Verify fleet readiness and classify boxes into v2 (ansible) vs v3 (bayd)."""
    from bay_cli import v3_migrate

    fleet_dir = _resolve_fleet_dir(ctx, fleet)
    report = v3_migrate.preflight_fleet(fleet_dir, env, boxes=box or None)
    data = report.to_dict()

    if console.want_json(as_json):
        _emit_json(data)
    else:
        title = report.fleet_name or fleet_dir.name
        console.header(f"Bay v3 Migration Preflight ({title} / {env})")
        console.info(
            f"v2 boxes (ansible): {', '.join(report.v2_boxes) or 'none'} | "
            f"v3 boxes (bayd): {', '.join(report.v3_boxes) or 'none'}"
        )
        console.info(
            f"Lockfiles checked: {report.lockfiles_checked} | "
            f"Signing key: {'present' if report.has_signing_key else 'not provisioned'}"
        )
        if report.recommended_order:
            console.info(f"Recommended rollout order: {' -> '.join(report.recommended_order)}")
        for warn in report.warnings:
            console.warning(warn)
        for issue in report.issues:
            console.error(issue)
        if report.ok:
            console.success("Preflight passed.")

    if not report.ok:
        raise typer.Exit(code=1)


@app.command("prepare")
def prepare(
    ctx: typer.Context,
    box_name: Annotated[str, typer.Argument(help="Box name from bay.fleet.toml to prepare.")],
    generate_keys: Annotated[
        bool,
        typer.Option(
            "--generate-keys/--no-generate-keys",
            help="Generate or reuse Ed25519 fleet signing and X25519 box keys.",
        ),
    ] = True,
    endpoint: Annotated[
        str | None,
        typer.Option("--endpoint", help="Planned bayd HTTP endpoint for next-step hints."),
    ] = None,
    fleet: Annotated[
        Path | None,
        typer.Option("--fleet", help="Path to fleet repository root."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Provision signing/box keys and emit Ansible role vars for zero-downtime bayd install."""
    from bay_cli import v3_migrate

    fleet_dir = _resolve_fleet_dir(ctx, fleet)
    try:
        result = v3_migrate.prepare_box_migration(
            fleet_dir,
            box_name,
            generate_keys=generate_keys,
            endpoint=endpoint,
        )
    except (OSError, ValueError) as exc:
        _fail(str(exc), as_json=as_json)
        return

    if console.want_json(as_json):
        _emit_json(result)
    else:
        console.header(f"Prepared Box '{box_name}' for Bay v3")
        console.success(f"Public keys written to {result['keys_public_path']}")
        console.info(f"Private keys directory (mode 0700): {result['keys_private_dir']}")
        console.info(f"Signing key ID: {result['signing_key_id'] or 'none'}")
        for idx, step in enumerate(result["next_steps"], start=1):
            console.info(f"{idx}. {step}")


@app.command("verify")
def verify(
    ctx: typer.Context,
    box_name: Annotated[str, typer.Argument(help="Target box name to verify.")],
    endpoint: Annotated[
        str,
        typer.Option("--endpoint", help="Target box bayd URL (e.g. http://100.64.0.10:9443)."),
    ],
    manifest_path: Annotated[
        Path | None,
        typer.Option("--manifest", help="Path to compiled HostManifest JSON file."),
    ] = None,
    env: Annotated[
        str | None,
        typer.Option("--env", "-e", help="Environment name when compiling manifest from fleet."),
    ] = None,
    token: Annotated[
        str | None,
        typer.Option("--token", envvar="BAYD_BEARER_TOKEN", help="Bearer token for bayd API."),
    ] = None,
    device: Annotated[
        str | None,
        typer.Option("--device", envvar="BAYD_TAILNET_DEVICE", help="Tailnet device header."),
    ] = None,
    fleet: Annotated[
        Path | None,
        typer.Option("--fleet", help="Path to fleet repository root."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Run read-only POST /v1/adopt to prove 100% zero-restart container adoption."""
    from bay_cli import v3_migrate

    fleet_dir = _resolve_fleet_dir(ctx, fleet)
    try:
        manifest = v3_migrate.load_or_compile_manifest(
            fleet_dir,
            box_name,
            env=env,
            manifest_path=manifest_path,
        )
    except (OSError, ValueError) as exc:
        _fail(str(exc), as_json=as_json)
        return

    report = v3_migrate.verify_zero_restart_adoption(
        manifest,
        endpoint,
        token=token,
        device=device,
    )
    data = report.to_dict()

    if console.want_json(as_json):
        _emit_json(data)
    else:
        console.header(f"Zero-Restart Adoption Verification ({box_name})")
        if not report.ok:
            console.error(report.error or "Adoption verification failed")
        else:
            console.info(
                f"Zero-restart adopted (NoOp): {len(report.zero_restart_adopted)} | "
                f"Would recreate: {len(report.would_recreate)}"
            )
            for item in report.would_recreate:
                reasons = ", ".join(str(r) for r in (item.get("reasons") or ())) or "drift"
                console.warning(f"  {item.get('name')}: {item.get('action')} ({reasons})")
            if report.safe_for_zero_downtime_cutover:
                console.success("Safe for zero-downtime cutover (0 containers would restart).")
            else:
                console.error("Cutover blocked: one or more containers would restart.")

    if not report.safe_for_zero_downtime_cutover:
        raise typer.Exit(code=1)


@app.command("cutover")
def cutover(
    ctx: typer.Context,
    box_name: Annotated[str, typer.Argument(help="Target box name to cut over to bayd.")],
    endpoint: Annotated[
        str,
        typer.Option("--endpoint", help="Target box bayd URL (e.g. http://100.64.0.10:9443)."),
    ],
    manifest_path: Annotated[
        Path | None,
        typer.Option("--manifest", help="Path to compiled HostManifest JSON file."),
    ] = None,
    env: Annotated[
        str | None,
        typer.Option("--env", "-e", help="Environment name when compiling manifest from fleet."),
    ] = None,
    allow_recreate: Annotated[
        bool,
        typer.Option(
            "--allow-recreate",
            help="Allow cutover even when drift would restart one or more containers.",
        ),
    ] = False,
    token: Annotated[
        str | None,
        typer.Option("--token", envvar="BAYD_BEARER_TOKEN", help="Bearer token for bayd API."),
    ] = None,
    device: Annotated[
        str | None,
        typer.Option("--device", envvar="BAYD_TAILNET_DEVICE", help="Tailnet device header."),
    ] = None,
    fleet: Annotated[
        Path | None,
        typer.Option("--fleet", help="Path to fleet repository root."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Apply signed manifest via bayd, verify v2 receipt, and switch box engine to bayd."""
    from bay_cli import v3_migrate

    fleet_dir = _resolve_fleet_dir(ctx, fleet)
    try:
        manifest = v3_migrate.load_or_compile_manifest(
            fleet_dir,
            box_name,
            env=env,
            manifest_path=manifest_path,
        )
    except (OSError, ValueError) as exc:
        _fail(str(exc), as_json=as_json)
        return

    result = v3_migrate.cutover_box(
        fleet_dir,
        box_name,
        endpoint,
        allow_recreate=allow_recreate,
        manifest=manifest,
        token=token,
        device=device,
    )
    data = result.to_dict()

    if console.want_json(as_json):
        _emit_json(data)
    else:
        console.header(f"Bay v3 Cutover ({box_name})")
        if result.ok:
            console.success(
                f"Box '{box_name}' migrated to engine=bayd at {result.endpoint} "
                f"(receipt verified: {result.receipt_verified})."
            )
            console.info(f"State updated: {result.state_path}")
        else:
            console.error(result.refused_reason or "Cutover failed")

    if not result.ok:
        raise typer.Exit(code=1)


@app.command("rollback")
def rollback(
    ctx: typer.Context,
    box_name: Annotated[str, typer.Argument(help="Target box name to revert to v2 Ansible.")],
    reason: Annotated[
        str,
        typer.Option("--reason", "-r", help="Reason recorded in rollback history."),
    ] = "",
    fleet: Annotated[
        Path | None,
        typer.Option("--fleet", help="Path to fleet repository root."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Revert a box's engine marker back to v2 Ansible without touching running containers."""
    from bay_cli import v3_migrate

    fleet_dir = _resolve_fleet_dir(ctx, fleet)
    result = v3_migrate.rollback_box_to_v2(fleet_dir, box_name, reason=reason)

    if console.want_json(as_json):
        _emit_json(result)
    else:
        console.header(f"Rollback '{box_name}' to Bay v2 (ansible)")
        if result["ok"]:
            console.success(
                f"Box '{box_name}' engine reverted {result['previous_engine']} -> ansible."
            )
            for idx, step in enumerate(result["next_steps"], start=1):
                console.info(f"{idx}. {step}")
        else:
            console.error("Rollback recorded, but one or more v2 fleet artifacts had issues.")

    if not result["ok"]:
        raise typer.Exit(code=1)


@app.command("status")
def status(
    ctx: typer.Context,
    env: Annotated[
        str | None,
        typer.Option("--env", "-e", help="Filter boxes by environment name."),
    ] = None,
    fleet: Annotated[
        Path | None,
        typer.Option("--fleet", help="Path to fleet repository root."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Show the v2/v3 engine status of every box in the fleet."""
    from bay_cli import v3_migrate

    fleet_dir = _resolve_fleet_dir(ctx, fleet)
    try:
        summary = v3_migrate.migration_status(fleet_dir, env=env)
    except (OSError, ValueError) as exc:
        _fail(str(exc), as_json=as_json)
        return

    if console.want_json(as_json):
        _emit_json(summary)
    else:
        console.header(f"Bay v3 Migration Status ({summary['fleet_name']})")
        console.info(
            f"Total boxes: {summary['total_boxes']} | "
            f"v2 (ansible): {summary['v2_count']} | "
            f"v3 (bayd): {summary['v3_count']}"
        )
        for row in summary["boxes"]:
            ep = f" ({row['endpoint']})" if row.get("endpoint") else ""
            console.info(f"  {row['box_name']} [{row['env']}]: engine={row['engine']}{ep}")
