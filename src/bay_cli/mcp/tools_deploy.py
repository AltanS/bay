"""``bay_up``, ``bay_rollback``, ``bay_deploy`` and ``bay_restart``: the tools that change boxes.

Each one checks its arguments, then runs one ``bay`` command as an operation
(:mod:`bay_cli.mcp.operations`). ``bay`` keeps every check of its own: no tool can pass a
flag that switches one off, and none takes free text for a command line.

Two tools also need an earlier step. ``bay_up`` applies a saved plan, approved by a
human when the plan asks for that. A live ``bay_deploy`` names a check run of the same
arguments on the same fleet commit.
"""
from __future__ import annotations

import hashlib
import json
import re
import shlex
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from bay_cli.errors import BayError
from bay_cli.mcp.config import validate_safe_ident
from bay_cli.mcp.operations import (
    DEFAULT_WAIT_SECONDS,
    MAX_WAIT_SECONDS,
    OperationSnapshot,
    get_operation_manager,
)
from bay_cli.mcp.protocol import (
    APPROVAL_REQUIRED,
    DENYLISTED_OPERATION,
    NOT_FOUND,
    POLICY_REFUSED,
    VALIDATION_ERROR,
    McpToolError,
)
from bay_cli.mcp.registry import (
    MUTATING_ANNOTATIONS,
    McpRegistry,
    ToolContext,
    ToolSpec,
)
from bay_cli.mcp.runner import bay_args, read_json

PLAN_ID_RE: Final = re.compile(r"[0-9a-f]{12}")
#: One Ansible tag, or several with commas. No space, and never a leading dash.
_TAGS_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_,-]*")
_MAX_NAMES: Final = 50
#: After this a check run says too little about the box. It is also how long ``bay deploy``
#: keeps its choice about the infrastructure roles.
MAX_CHECK_AGE_SECONDS: Final = 60 * 60
#: ``--to`` value for "the pin before this one", which ``bay rollback`` does without ``--to``.
_PREVIOUS: Final = "previous"

# ``data.reason`` of a refusal, for the cases that share an error code.
PLAN_BLOCKED: Final = "PLAN_BLOCKED"
#: The plan or the check run no longer describes what would happen now.
PLAN_STALE: Final = "PLAN_STALE"
CHECK_REQUIRED: Final = "CHECK_REQUIRED"
CHECK_MISMATCH: Final = "CHECK_MISMATCH"

# ── schemas ─────────────────────────────────────────────────────────────────

_FLEET: Final[Mapping[str, Any]] = {
    "type": "string",
    "description": "Registered fleet name. Omit it when there is only one fleet.",
}
_WAIT: Final[Mapping[str, Any]] = {
    "type": "number",
    "minimum": 0,
    "maximum": MAX_WAIT_SECONDS,
    "default": DEFAULT_WAIT_SECONDS,
    "description": "Wait this long for the end. After that, ask bay_op_status.",
}
_BOX_ENV: Final[Mapping[str, Any]] = {
    "type": "string",
    "description": "Box env: an inventory in hosts/, for example production. Not a deploy env.",
}
_REGION: Final[Mapping[str, Any]] = {
    "type": "string",
    "description": "Only the box of this region. Omit it for every box of the env.",
}


def _schema(required: Sequence[str], **properties: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(required),
        "properties": {"fleet": _FLEET, **properties, "wait_seconds": _WAIT},
    }


_UP_SCHEMA: Final = _schema(
    ["plan_id"],
    plan_id={
        "type": "string",
        "pattern": f"^{PLAN_ID_RE.pattern}$",
        "description": "From bay_plan. The plan also names the env and the project.",
    },
)
_ROLLBACK_SCHEMA: Final = _schema(
    ["env", "project"],
    env={
        "type": "string",
        "description": "Deploy env: a [deploy.<env>] of the project's bay.toml. Not a box env.",
    },
    project={"type": "string"},
    to={
        "type": "string",
        "description": "Commit to roll the code back to; its image must still be on the box. "
        f"Omit it, or pass {_PREVIOUS}, for the pin before this one.",
    },
)
_DEPLOY_SCHEMA: Final = _schema(
    ["playbook", "env"],
    playbook={
        "type": "string",
        "enum": ["deploy", "provision"],
        "description": "deploy: services, and the rig when needed. provision: the base system.",
    },
    env=_BOX_ENV,
    rig={
        "type": "boolean",
        "default": False,
        "description": "Always include the rig (proxy, firewall, backups). Only for deploy.",
    },
    tags={
        "type": "array",
        "items": {"type": "string"},
        "minItems": 1,
        "maxItems": _MAX_NAMES,
        "description": "Only the tasks with these Ansible tags. Omit it for all of them.",
    },
    region=_REGION,
    check_only={
        "type": "boolean",
        "default": True,
        "description": "true: Ansible check mode, changes nothing. false: apply it.",
    },
    check_operation_id={
        "type": "string",
        "description": "Required with check_only=false: a check run of the last 60 minutes "
        "that succeeded, with the same arguments and fleet commit.",
    },
)
_RESTART_SCHEMA: Final = _schema(
    ["env", "services"],
    env=_BOX_ENV,
    services={
        "type": "array",
        "items": {"type": "string"},
        "minItems": 1,
        "maxItems": _MAX_NAMES,
        "uniqueItems": True,
        "description": "App services of services.yml. No accessories and no rig containers.",
    },
    region=_REGION,
)


# ── shared ──────────────────────────────────────────────────────────────────


def _optional_ident(args: Mapping[str, Any], name: str) -> str | None:
    value = args.get(name)
    return None if value is None else validate_safe_ident(value, name)


def _run(
    kind: str,
    argv: Sequence[str],
    args: Mapping[str, Any],
    ctx: ToolContext,
    fleet_dir: Path,
    *,
    expect_json: bool,
    metadata: Mapping[str, Any],
    mutating: bool = True,
) -> dict[str, Any]:
    snapshot = get_operation_manager().start(
        kind,
        argv,
        fleet_dir=fleet_dir,
        mutating=mutating,
        ctx=ctx,
        expect_json=expect_json,
        wait_seconds=args.get("wait_seconds", DEFAULT_WAIT_SECONDS),
        metadata=metadata,
    )
    return snapshot.payload()


def _operator_command(fleet_dir: Path, *args: str) -> str:
    """A command line for the operator. ``--fleet`` takes a folder, not a fleet name."""
    return shlex.join(["bay", "--fleet", str(fleet_dir), *args])


# ── bay_up ──────────────────────────────────────────────────────────────────


def _load_plan(fleet_dir: Path, plan_id: object) -> dict[str, Any]:
    if not isinstance(plan_id, str) or not PLAN_ID_RE.fullmatch(plan_id):
        raise McpToolError(
            VALIDATION_ERROR,
            "invalid plan_id",
            hint="A plan_id is 12 hex digits. Take it from the result of bay_plan.",
            data={"field": "plan_id"},
        )
    path = fleet_dir / "plans" / f"{plan_id}.json"
    if not path.is_file():
        raise McpToolError(
            NOT_FOUND,
            f"this fleet has no saved plan {plan_id}",
            hint="Make one with bay_plan, in the same fleet.",
            data={"plan_id": plan_id},
        )
    plan = read_json(path)
    if plan is None:
        raise McpToolError(
            VALIDATION_ERROR,
            f"the saved plan {plan_id} is damaged",
            hint="Make a new one with bay_plan.",
            data={"plan_id": plan_id},
        )
    return plan


def _is_approved(fleet_dir: Path, plan_id: str, plan: Mapping[str, Any]) -> bool:
    """True when ``bay approve`` approved this very plan. ``bay up`` checks it again."""
    approval = read_json(fleet_dir / "plans" / f"{plan_id}.approved") or {}
    digest = plan.get("plan_sha256")
    return isinstance(digest, str) and approval.get("plan_sha256") == digest


def _require_go(fleet_dir: Path, plan_id: str, plan: Mapping[str, Any]) -> None:
    """Raise unless the saved plan may run now.

    A client with MCP elicitation could ask its human right here. Bay's server sends no
    requests yet, so the answer is always the command for the operator.
    """
    verdict = plan.get("verdict")
    data: dict[str, Any] = {"plan_id": plan_id, "verdict": verdict}
    if plan.get("remove"):
        command = _operator_command(fleet_dir, "up", str(plan.get("env")), "--plan-id", plan_id)
        raise McpToolError(
            DENYLISTED_OPERATION,
            f"plan {plan_id} removes a project, and bay_up only deploys",
            hint=f"The operator runs: {command}",
            data=data,
        )
    if verdict == "auto" or (verdict == "approve" and _is_approved(fleet_dir, plan_id, plan)):
        return
    if verdict == "approve":
        command = _operator_command(fleet_dir, "approve", plan_id) + ' --reason "<why>"'
        raise McpToolError(
            APPROVAL_REQUIRED,
            f"plan {plan_id} has destructive or shared steps, and no human approved it",
            hint=f"Show the operator those steps. The operator runs: {command} "
            "Then call bay_up again. Never approve a plan yourself.",
            data={**data, "command": command},
        )
    if verdict == "blocked":
        raise McpToolError(
            POLICY_REFUSED,
            f"plan {plan_id} is blocked, and no approval can change that",
            hint="Fix the blockers, then make a new plan with bay_plan.",
            data={**data, "reason": PLAN_BLOCKED, "blockers": plan.get("blockers") or []},
        )
    raise McpToolError(
        POLICY_REFUSED,
        f"plan {plan_id} cannot run: its verdict is {verdict!r}",
        hint="Make a new plan with bay_plan.",
        data={**data, "reason": PLAN_STALE},
    )


def _up(args: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
    fleet_dir = ctx.config.resolve_fleet(args.get("fleet"))
    plan = _load_plan(fleet_dir, args.get("plan_id"))
    plan_id: str = args["plan_id"]
    _require_go(fleet_dir, plan_id, plan)
    # From the plan, so the caller cannot combine a plan with another env.
    env = validate_safe_ident(plan.get("env"), "env")
    project = _optional_ident(plan, "project")  # None: a plan for the whole env
    return _run(
        "bay_up",
        bay_args("up", env, options={"project": project, "plan-id": plan_id, "json": True}),
        args,
        ctx,
        fleet_dir,
        expect_json=True,
        metadata={"plan_id": plan_id, "env": env, "project": project},
    )


# ── bay_rollback ────────────────────────────────────────────────────────────


def _rollback(args: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
    fleet_dir = ctx.config.resolve_fleet(args.get("fleet"))
    env = validate_safe_ident(args.get("env"), "env")
    project = validate_safe_ident(args.get("project"), "project")
    to = _optional_ident(args, "to")
    commit = None if to == _PREVIOUS else to  # `--to previous` would look for such a commit
    return _run(
        "bay_rollback",
        bay_args("rollback", env, options={"project": project, "to": commit, "json": True}),
        args,
        ctx,
        fleet_dir,
        expect_json=True,
        metadata={"env": env, "project": project, "to": to or _PREVIOUS},
    )


# ── bay_deploy ──────────────────────────────────────────────────────────────


def _tags(value: object) -> list[str] | None:
    """The tags sorted and without repeats, because their order means nothing to Ansible."""
    if value is None:
        return None
    parts: set[str] = set()
    for tag in value if isinstance(value, list) else [value]:
        if not isinstance(tag, str) or not _TAGS_RE.fullmatch(tag):
            raise McpToolError(
                VALIDATION_ERROR,
                f"invalid tag: {str(tag)[:80]!r}",
                hint="A tag has only letters, digits, '_' and '-', and no leading dash.",
                data={"field": "tags"},
            )
        parts.update(part for part in tag.split(",") if part)
    return sorted(parts)


def deploy_fingerprint(fleet_dir: Path, request: Mapping[str, Any]) -> str:
    """One hash over all that decides what a deploy does. Any difference changes it."""
    text = json.dumps({"fleet": str(fleet_dir.resolve()), **request}, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _needs_check(message: str, reason: str, **data: Any) -> McpToolError:
    return McpToolError(
        APPROVAL_REQUIRED,
        message,
        hint="Call bay_deploy with the same arguments and check_only=true. When it succeeded, "
        "show the operator what would change, then pass its operation_id as "
        "check_operation_id with check_only=false.",
        data={"reason": reason, **data},
    )


def _now() -> datetime:
    return datetime.now(UTC)


def _require_fresh(check: OperationSnapshot) -> None:
    """Raise when the check run started too long ago, or at a time that makes no sense."""
    try:
        age = (_now() - datetime.fromisoformat(check.started_at)).total_seconds()
    except (TypeError, ValueError):  # no date, or one without a time zone
        age = -1.0
    if not 0 <= age <= MAX_CHECK_AGE_SECONDS:
        raise _needs_check(
            f"the check run {check.operation_id} is older than "
            f"{MAX_CHECK_AGE_SECONDS // 60} minutes",
            PLAN_STALE,
        )


def _cached_infra_choice(fleet_dir: Path, env: str | None = None) -> bool | None:
    """What ``bay deploy`` would decide about the infrastructure roles without asking a box.
    None: it would ask, so the answer is open."""
    from bay_cli.commands.ops import _consumer_ref, _read_rig_cache
    from bay_cli.context import cache_dir_for, package_root
    from bay_cli.paths import read_installed_version

    version = read_installed_version(package_root()) or "unknown"
    return _read_rig_cache(
        cache_dir_for(fleet_dir), version=version, consumer_ref=_consumer_ref(fleet_dir), env=env
    )


def _checked_infra_choice(
    check: OperationSnapshot, fleet_dir: Path, env: str | None = None
) -> bool:
    """Whether the live run includes the infrastructure roles: as its check run did.

    ``bay deploy`` decides that for itself, each time. "Yes" can be passed on as ``--rig``.
    There is no flag for "no", so then the live run may start only while ``bay`` still has
    that answer in its cache.
    """
    if check.infra_roles is None:
        raise _needs_check(
            f"the check run {check.operation_id} does not say whether it included the "
            "infrastructure roles",
            CHECK_REQUIRED,
        )
    if not check.infra_roles and _cached_infra_choice(fleet_dir, env=env) is not False:
        raise _needs_check(
            "the check run left out the infrastructure roles, and a live run could now "
            "include them",
            PLAN_STALE,
        )
    return check.infra_roles


def _require_check(
    check_id: str | None, fleet_dir: Path, request: Mapping[str, Any], ctx: ToolContext
) -> OperationSnapshot:
    """The check run ``check_id``. Raises unless it is a good one of exactly this
    ``request``."""
    if request["fleet_head_sha"] is None:
        raise McpToolError(
            POLICY_REFUSED,
            "the fleet has no git commit, so no check run can be tied to it",
            hint="The operator commits the fleet, or runs the deploy.",
        )
    if check_id is None:
        raise _needs_check("a live run needs the check_operation_id of a check run", CHECK_REQUIRED)
    try:
        check = get_operation_manager().get_status(check_id, ctx=ctx, fleet_dir=fleet_dir)
    except McpToolError as exc:
        if exc.code != NOT_FOUND:
            raise
        raise _needs_check(f"this fleet has no operation {check_id}", CHECK_REQUIRED) from exc

    stored = check.metadata or {}
    if check.kind != "bay_deploy" or check.mutating or stored.get("check_only") is not True:
        raise _needs_check(f"operation {check_id} is not a check run", CHECK_REQUIRED)
    if check.status != "succeeded" or check.exit_code != 0 or check.cancel_requested:
        raise _needs_check(
            f"the check run {check_id} did not succeed: {check.status}",
            CHECK_REQUIRED,
            check_status=check.status,
        )
    if stored.get("deploy_fingerprint") == deploy_fingerprint(fleet_dir, request):
        _require_fresh(check)
        return check
    changed = [name for name, value in request.items() if stored.get(name) != value]
    if changed == ["fleet_head_sha"]:
        raise _needs_check("the fleet has another commit than in the check run", PLAN_STALE)
    raise _needs_check(
        f"the check run {check_id} had other arguments", CHECK_MISMATCH, changed=changed
    )


def _require_no_pull(fleet_dir: Path) -> None:
    """Raise when ``bay`` would first pull the fleet, and so deploy an unchecked commit."""
    from bay_cli import fleetsync

    try:
        if fleetsync.where(fleet_dir) != fleetsync.TOPLEVEL:
            return  # a folder in a bigger repo, which bay never pulls
        state = fleetsync.state(fleet_dir)
        problem = state.unreachable
    except (BayError, OSError) as exc:
        problem = str(exc)
    if problem is not None:
        raise McpToolError(
            POLICY_REFUSED,
            f"cannot tell whether the fleet is up to date: {problem}",
            hint="The operator fixes the git remote of the fleet.",
        )
    if state.behind:
        raise _needs_check(
            f"the fleet remote has {state.behind} commit(s) that the check run did not see",
            PLAN_STALE,
        )


def _deploy(args: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
    from bay_cli import gitrepo

    fleet_dir = ctx.config.resolve_fleet(args.get("fleet"))
    playbook = args.get("playbook")
    if playbook not in ("deploy", "provision"):
        raise McpToolError(VALIDATION_ERROR, "playbook must be deploy or provision")
    env = validate_safe_ident(args.get("env"), "env")
    region = _optional_ident(args, "region")
    tags = _tags(args.get("tags"))
    rig = args.get("rig", False) is True
    if rig and playbook == "provision":
        raise McpToolError(
            VALIDATION_ERROR,
            "rig goes with playbook=deploy only",
            hint="provision always runs the whole base system.",
            data={"field": "rig"},
        )
    request = {
        "playbook": playbook,
        "env": env,
        "rig": rig,
        "tags": tags,
        "region": region,
        "fleet_head_sha": gitrepo.head(fleet_dir),
    }
    # Everything but a plain `false` is a check run.
    check_only = args.get("check_only", True) is not False
    if not check_only:
        check = _require_check(args.get("check_operation_id"), fleet_dir, request, ctx)
        if playbook == "deploy" and not rig and not tags:
            rig = _checked_infra_choice(check, fleet_dir, env=env)
        _require_no_pull(fleet_dir)

    # Ansible's own option, so it stands after the env, where bay hands arguments on.
    # `bay` looks for it there too, and then pushes no fleet commit.
    passed_on = ["--check"] if check_only else []
    options = {"rig": rig, "tags": ",".join(tags) if tags else None, "region": region}
    payload = _run(
        "bay_deploy",
        bay_args(playbook, env, *passed_on, options=options),
        args,
        ctx,
        fleet_dir,
        expect_json=False,
        mutating=not check_only,
        metadata={
            **request,
            "check_only": check_only,
            "deploy_fingerprint": deploy_fingerprint(fleet_dir, request),
        },
    )
    if check_only and payload["status"] == "succeeded":
        payload["next_actions"] = [
            "Nothing changed yet. Show the operator play_recap and the log. To apply it, call "
            "bay_deploy with the same arguments, check_only=false and "
            f'check_operation_id="{payload["operation_id"]}".'
        ]
    return payload


# ── bay_restart ─────────────────────────────────────────────────────────────


def _app_services(fleet_dir: Path) -> set[str]:
    """The names under ``services:`` of the compiled ``services.yml``."""
    from ruamel.yaml import YAML
    from ruamel.yaml.error import YAMLError

    from bay_cli.remove import FRAMEWORK_CONTAINERS

    path = fleet_dir / "group_vars" / "all" / "services.yml"
    try:
        document = YAML(typ="safe", pure=True).load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise McpToolError(
            NOT_FOUND,
            "this fleet has no group_vars/all/services.yml yet",
            hint="Nothing was deployed from this fleet, so there is nothing to restart.",
        ) from exc
    except (OSError, UnicodeDecodeError, YAMLError) as exc:
        raise McpToolError(
            POLICY_REFUSED,
            f"cannot read group_vars/all/services.yml: {type(exc).__name__}",
            hint="Run bay_check with kind=compile.",
        ) from exc
    services = document.get("services") if isinstance(document, dict) else None
    if not isinstance(services, dict):
        return set()
    names = {name for name in services if isinstance(name, str)}
    # `docker restart` goes by container name, so an app with such a name would hit the rig.
    return names - {*FRAMEWORK_CONTAINERS, "bayd"}


def _require_region(fleet_dir: Path, region: str) -> None:
    """``bay restart`` ignores a region it does not know, and restarts on every box."""
    from bay_cli.commands.ops import _resolve_target_host
    from bay_cli.context import Context

    if _resolve_target_host(Context.for_fleet_root(fleet_dir), region) is None:
        raise McpToolError(
            VALIDATION_ERROR,
            f"this fleet has no region {region}",
            hint="Omit region for a fleet with one box per env.",
            data={"field": "region"},
        )


def _restart(args: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
    fleet_dir = ctx.config.resolve_fleet(args.get("fleet"))
    env = validate_safe_ident(args.get("env"), "env")
    region = _optional_ident(args, "region")
    given = args.get("services")
    if not isinstance(given, list) or not given:
        raise McpToolError(
            VALIDATION_ERROR,
            "services must name at least one service",  # without one, bay restarts them all
            data={"field": "services"},
        )
    services = [validate_safe_ident(name, "services") for name in given]
    known = _app_services(fleet_dir)
    unknown = [name for name in services if name not in known]
    if unknown:
        raise McpToolError(
            VALIDATION_ERROR,
            f"not an app service of this fleet: {', '.join(unknown)}",
            hint="Use names from `available`. Accessories and rig containers cannot be "
            "restarted here; the operator does that.",
            data={"field": "services", "unknown": unknown, "available": sorted(known)},
        )
    if region is not None:
        _require_region(fleet_dir, region)
    return _run(
        "bay_restart",
        bay_args("restart", *services, options={"env": env, "region": region}),
        args,
        ctx,
        fleet_dir,
        expect_json=False,
        metadata={"env": env, "services": services, "region": region},
    )


# ── registration ────────────────────────────────────────────────────────────


def register(registry: McpRegistry) -> None:
    registry.add_tool(
        ToolSpec(
            name="bay_up",
            title="Deploy a saved plan",
            description=(
                "Pin and deploy a plan that bay_plan saved. A plan with destructive or shared "
                "steps first needs `bay approve` from a human. Refuses a blocked or stale plan. "
                "receipt_unpushed=true means that the deploy worked: do not repeat it."
            ),
            input_schema=_UP_SCHEMA,
            handler=_up,
            min_mode="deploy",
            annotations=MUTATING_ANNOTATIONS,
        )
    )
    registry.add_tool(
        ToolSpec(
            name="bay_rollback",
            title="Roll a project back",
            description=(
                "Return one project to its previous pin and code, or its code to the commit in "
                "`to`. It then stays frozen: a push builds but does not deploy, until a new "
                "bay_up. Bay refuses a rollback with a destructive step."
            ),
            input_schema=_ROLLBACK_SCHEMA,
            handler=_rollback,
            min_mode="deploy",
            annotations=MUTATING_ANNOTATIONS,
        )
    )
    registry.add_tool(
        ToolSpec(
            name="bay_deploy",
            title="Run the deploy or provision playbook",
            description=(
                "Run Bay's Ansible playbooks on the boxes of an env, for the rig and the base "
                "system. For an app change use bay_plan and bay_up. By default a check run that "
                "changes nothing. A live run (check_only=false) needs the check_operation_id of "
                "a check run of the last 60 minutes that succeeded, with the same arguments and "
                "fleet commit. infra_roles in the result says whether the rig is part of it."
            ),
            input_schema=_DEPLOY_SCHEMA,
            handler=_deploy,
            min_mode="deploy",
            annotations=MUTATING_ANNOTATIONS,
        )
    )
    registry.add_tool(
        ToolSpec(
            name="bay_restart",
            title="Restart app services",
            description=(
                "Restart the running containers of the named app services. It picks up no new "
                "image, config or secret; for those use bay_plan and bay_up."
            ),
            input_schema=_RESTART_SCHEMA,
            handler=_restart,
            min_mode="deploy",
            annotations=MUTATING_ANNOTATIONS,
        )
    )
