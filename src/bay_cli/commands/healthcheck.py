"""`bay healthcheck <env>` — post-deploy reachability audit.

Hits every public service's domains via HTTPS and reports 2xx/3xx as
pass, 4xx/5xx/timeout/TLS-error as fail. Runs automatically after every
successful `bay deploy` unless `--skip-healthcheck` is passed.

See src/bay_cli/healthcheck.py for the probe logic.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import typer
import yaml

from bay_cli import console, secrets_check
from bay_cli.commands.ops import _validate_env
from bay_cli.config import StackConfig
from bay_cli.context import context_from
from bay_cli.errors import BayError
from bay_cli.healthcheck import (
    CheckResult,
    render_results,
    run_healthcheck,
    summarize,
)


def _emit_json(env: str, results: list[CheckResult]) -> None:
    summary = summarize(results)
    payload = {
        "env": env,
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "results": [r.to_dict() for r in results],
        "summary": summary,
    }
    console.emit_result(payload, command="healthcheck")


def _emit_rich(env: str, consumer: str, results: list[CheckResult]) -> None:
    summary = summarize(results)
    header = f"Post-deploy healthcheck ({consumer} [{env}] — {summary['total']} checks)"
    console.header(header)
    render_results(
        results,
        headline="Not all services are healthy.",
    )


def _region_vars(
    cfg: StackConfig, root: Path, env: str, groups: set[str] | None
) -> dict[str, dict[str, str]]:
    """The domain variables of ``env``'s regions only, for templated domains."""
    found = cfg.resolve_region_vars(env)
    if groups is None:
        return found
    mine = {name: values for name, values in found.items() if name in groups}
    if mine:
        return mine
    # Every region folder belongs to another env: read all, then the env.
    merged: dict[str, str] = {}
    for folder in ("all", env):
        main_yml = root / "group_vars" / folder / "main.yml"
        if not main_yml.is_file():
            continue
        try:
            data = yaml.safe_load(main_yml.read_text())
        except yaml.YAMLError:
            continue
        if isinstance(data, dict):
            merged.update(
                {k: str(v) for k, v in data.items() if type(v) in (str, int, float)}
            )
    return {name: merged for name in groups} if merged else {}


def healthcheck(
    ctx: typer.Context,
    env: str = typer.Argument(..., help="Target environment (e.g. 'production', 'testing')."),
    include_vpn: bool = typer.Option(
        False,
        "--include-vpn",
        help=(
            "Include fully VPN-only services (access: vpn with no "
            "public_routes). By default they are skipped because they "
            "require tailnet context to reach."
        ),
    ),
    service_filter: str | None = typer.Option(
        None,
        "--service",
        help="Check only the named service (useful for partial-deploy debugging).",
    ),
) -> None:
    """Hit every public service's domains and report reachability.

    Only the services of the env are probed: those without `regions`, and
    those with one of the env's groups. An unknown env or --service fails.

    Exit code is non-zero if any service returns 4xx/5xx, times out,
    or has a TLS error. Skipped services (VPN-only) don't count against
    the exit code.

    Note: this catches "container down entirely", "Traefik misconfigured",
    "TLS cert expired", and "container restart loop". The nginx-up-but-
    Node-dead supervisor pattern (a static-served root path masking a dead
    backend) is caught when the service declares `healthcheck_path:` in
    services.yml — the probe hits that path instead of `/`, exercising the
    dynamic backend. Without `healthcheck_path:`, the root is probed and
    the supervisor pattern can still slip through.

    Examples:

        bay healthcheck production
        bay healthcheck production --service myapp
        bay healthcheck production --include-vpn
    """
    root = context_from(ctx).fleet_root
    # Consumer name for the header — use the root dir's folder name.
    consumer = Path(root).name

    _validate_env(env, root)

    cfg = StackConfig(root)
    services = cfg.get_services()
    groups = secrets_check.env_groups(root, env)
    placed = secrets_check.entries_for_groups(services, groups)
    if service_filter is not None and service_filter not in placed:
        if service_filter in services:
            raise BayError(
                f"Service '{service_filter}' does not run on env '{env}'",
                hint="Its `regions` hold no group of this env.",
            )
        available = ", ".join(sorted(placed))
        raise BayError(
            f"Service '{service_filter}' not found in services.yml",
            hint=f"Services of {env}: {available}" if available else None,
        )
    if not placed:
        console.warning(
            f"No services of env '{env}' in services.yml — nothing to check."
        )
        if console.is_json_mode():
            _emit_json(env, [])
        raise typer.Exit(code=0)

    results = run_healthcheck(
        placed,
        include_vpn=include_vpn,
        only=service_filter,
        region_vars=_region_vars(cfg, root, env, groups),
    )

    if console.is_json_mode():
        _emit_json(env, results)
    else:
        _emit_rich(env, consumer, results)

    summary = summarize(results)
    if summary["failed"]:
        raise typer.Exit(code=1)
