"""``bay migrate``: zero-downtime, reversible v2-to-v3 server migration commands."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any

import typer

from bay_cli import console
from bay_cli.context import Context, context_from

app = typer.Typer(
    help="Zero-downtime, reversible v2-to-v3 server migration workflow.",
    no_args_is_help=True,
)


def _fleet_root(ctx: typer.Context, fleet: Path | None) -> Path:
    """The fleet of this command, found the same way as for every other verb.

    The fleet line that Bay prints uses the same order, so the two cannot differ.
    """
    cx = Context.resolve(fleet) if fleet is not None else context_from(ctx)
    return cx.fleet_root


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

    fleet_dir = _fleet_root(ctx, fleet)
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

    fleet_dir = _fleet_root(ctx, fleet)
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
        if result["signing_key_created"] or result["box_key_created"]:
            console.success(f"Public keys written to {result['keys_public_path']}")
        else:
            console.info(f"Public keys unchanged: {result['keys_public_path']}")
        for warn in result["warnings"]:
            console.warning(warn)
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
    allow_unmanaged: Annotated[
        bool,
        typer.Option(
            "--allow-unmanaged",
            help="Accept managed containers that the manifest leaves out, after you checked them.",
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
    """Run read-only POST /v1/adopt to prove 100% zero-restart container adoption."""
    from bay_cli import v3_migrate

    fleet_dir = _fleet_root(ctx, fleet)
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
        allow_unmanaged=allow_unmanaged,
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
            if report.unmanaged_or_orphaned:
                console.warning(
                    "Managed on the box, not in the manifest: "
                    + ", ".join(report.unmanaged_or_orphaned)
                )
            if report.safe_for_zero_downtime_cutover:
                console.success("Safe for zero-downtime cutover (0 containers would restart).")
            else:
                console.error(
                    v3_migrate.cutover_block_reason(report, allow_unmanaged=allow_unmanaged)
                    or "Cutover blocked."
                )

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
    allow_unmanaged: Annotated[
        bool,
        typer.Option(
            "--allow-unmanaged",
            help="Accept managed containers that the manifest leaves out, after you checked them.",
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

    fleet_dir = _fleet_root(ctx, fleet)
    try:
        manifest = v3_migrate.load_or_compile_manifest(
            fleet_dir,
            box_name,
            env=env,
            manifest_path=manifest_path,
        )
        result = v3_migrate.cutover_box(
            fleet_dir,
            box_name,
            endpoint,
            allow_recreate=allow_recreate,
            allow_unmanaged=allow_unmanaged,
            manifest=manifest,
            token=token,
            device=device,
        )
    except (OSError, ValueError) as exc:
        _fail(str(exc), as_json=as_json)
        return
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
        for warn in result.warnings:
            console.warning(warn)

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

    fleet_dir = _fleet_root(ctx, fleet)
    try:
        result = v3_migrate.rollback_box_to_v2(fleet_dir, box_name, reason=reason)
    except (OSError, ValueError) as exc:
        _fail(str(exc), as_json=as_json)
        return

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

    fleet_dir = _fleet_root(ctx, fleet)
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
