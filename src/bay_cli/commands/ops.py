"""Operational commands: deploy, provision, restore, logs, restart."""

from __future__ import annotations

import contextlib
import json
import re
import shlex
import shutil
import subprocess
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Optional

import typer
import yaml
from rich.panel import Panel

from bay_cli import ansible, console, guards, paths, runner, secrets_check
from bay_cli.commands.output import LogOpt, route_command_output, take_log_option
from bay_cli.context import Context, cache_dir_for, context_from
from bay_cli.errors import BayError

# Re-export for clarity in the scrub helpers below — imported as
# `shlex_quote` locally so the intent (shell-quoting a user-supplied
# value before it crosses an ansible ad-hoc boundary) is explicit.
shlex_quote = shlex.quote

# A "{" that would open a Jinja block: "{{", "{%" or "{#".
_JINJA_OPEN_RE = re.compile(r"\{(?=[{%#])")


def _shell_arg(value: object) -> str:
    """Quote one value for a command string that goes to `_run_on_host`.

    The string passes through Ansible before it reaches the root shell on the
    box, so shell quoting alone is not enough:

    - Ansible renders `{{ ... }}` in the string on the machine that runs `bay`,
      also inside shell quotes. A closed and reopened quote (`{''{`) keeps the
      two braces apart for Ansible, and the shell joins them again.
    - Ansible reads a bare `chdir=/x` or `creates=/x` word as a module option
      and drops it from the command. Quotes prevent that.
    """
    text = str(value)
    quoted = shlex_quote(text)
    if quoted == text and "=" in text:
        quoted = f"'{text}'"
    return _JINJA_OPEN_RE.sub("{''", quoted)


def _rescue_interspersed_args(
    ctx: typer.Context,
    *,
    rig: bool = False,
    tags: Optional[str] = None,
    skip_validate: bool = False,
    region: Optional[str] = None,
) -> tuple[bool, Optional[str], bool, Optional[str]]:
    """Rescue known flags swallowed by allow_interspersed_args=False.

    When a positional argument (env) is consumed first, Typer/Click stops
    parsing options and dumps remaining tokens into ctx.args.  This scans
    ctx.args for known flags, promotes them, and removes them so they are
    not double-passed to ansible-playbook.

    It also drops a bare `--`. Click stops option parsing at the positional
    `env`, so the separator itself survives into ctx.args and used to be
    forwarded verbatim — ansible-playbook rejects it ("unrecognized
    arguments: --") and exits 2. That broke the dry-run form printed in both
    `provision --help` and `restore --help`; only `deploy` filtered it, and
    only by luck of a local list. Stripping it here fixes all three callers at
    the one point they share.
    """
    if not ctx.args:
        return rig, tags, skip_validate, region

    remaining: list[str] = []
    i = 0
    args = ctx.args

    while i < len(args):
        token = args[i]

        if token == "--":
            # Separator, not an argument. `-e x=--` and friends are untouched:
            # only a BARE `--` is dropped.
            i += 1
        elif token == "--rig" and not rig:
            rig = True
            console.warning("--rig placed after environment — rescued")
            i += 1
        elif token == "--skip-validate" and not skip_validate:
            skip_validate = True
            console.warning("--skip-validate placed after environment — rescued")
            i += 1
        elif token in ("--tags", "-t") and tags is None and i + 1 < len(args):
            tags = args[i + 1]
            console.warning(f"{token} {tags} placed after environment — rescued")
            i += 2
        elif token.startswith("--tags=") and tags is None:
            tags = token.split("=", 1)[1]
            console.warning(f"--tags={tags} placed after environment — rescued")
            i += 1
        elif token in ("--region", "-r") and region is None and i + 1 < len(args):
            region = args[i + 1]
            console.warning(f"{token} {region} placed after environment — rescued")
            i += 2
        elif token.startswith("--region=") and region is None:
            region = token.split("=", 1)[1]
            console.warning(f"--region={region} placed after environment — rescued")
            i += 1
        else:
            remaining.append(token)
            i += 1

    ctx.args = remaining
    return rig, tags, skip_validate, region


def _validate_env(env: str, root: Path) -> None:
    """Validate that the target environment or group exists.

    Accepts either an inventory filename (hosts/production) or a group name
    within a multi-region inventory (eu, na — groups inside hosts/production).
    """
    # Direct inventory file match (e.g., "production" → hosts/production)
    if (root / "hosts" / env).exists():
        return

    # Check if env is a group inside any inventory file (multi-region)
    hosts_dir = root / "hosts"
    if hosts_dir.is_dir():
        for inv_file in sorted(hosts_dir.iterdir()):
            if not inv_file.is_file():
                continue
            try:
                content = inv_file.read_text()
            except OSError:
                continue
            if f"[{env}]" in content:
                return

    available = sorted(p.name for p in hosts_dir.iterdir() if p.is_file()) if hosts_dir.is_dir() else []
    msg = f"Unknown environment '{env}' — no inventory file at hosts/{env}"
    if available:
        msg += f"\n  Available: {', '.join(available)}"
    raise BayError(msg)


def _run_playbook(
    cx: Context,
    playbook: str,
    env: str,
    tags: Optional[str],
    extra_args: list[str],
    *,
    skip_git_health: bool = False,
    profile: bool = False,
) -> None:
    bay_dir, root = cx.framework_root, cx.fleet_root

    _validate_env(env, root)
    if not skip_git_health:
        guards.check_git_health(bay_dir)

    tag_list = [t.strip() for t in tags.split(",")] if tags else None

    ansible.run_playbook(
        playbook,
        env,
        bay_dir=bay_dir,
        fleet_root=root,
        tags=tag_list,
        extra_args=extra_args or None,
        profile=profile,
    )


_OfflineOpt = typer.Option(
    False,
    "--offline",
    help="Do not fetch or push the fleet repo. The result is not on the remote: "
    "run `bay fleet push` after it. A deploy still compiles the fleet, and stops when "
    "a pinned app commit is not in the local repo cache.",
)
_AllowOlderBayOpt = typer.Option(
    False,
    "--allow-older-bay",
    help="Run although the fleet was last deployed with a newer Bay (bay_older). For a "
    "deliberate downgrade. This command writes nothing; bay up records the version.",
)
_AllowDirtyOpt = typer.Option(
    False,
    "--allow-dirty",
    help="Run even when the fleet has uncommitted files. They deploy, and no other "
    "machine can see them. Config files are the exception: a deploy copies them from "
    "the committed fleet and the pinned project commits.",
)


#: Tags that select the ``deploy_stack : Deploy config files`` task.
_CONFIG_FILES_TAGS = frozenset({"deploy_stack", "all"})


def _tag_values(args: Sequence[str], *names: str) -> set[str]:
    """Every tag given to the options ``names`` in ``args`` (``--x a,b`` or ``--x=a,b``)."""
    out: set[str] = set()
    for i, arg in enumerate(args):
        for name in names:
            if arg == name and i + 1 < len(args):
                value = args[i + 1]
            elif arg.startswith(name + "="):
                value = arg[len(name) + 1 :]
            else:
                continue
            out.update(t.strip() for t in value.split(",") if t.strip())
    return out


def _reaches_config_files(tags: str | None, passthrough: Sequence[str]) -> bool:
    """True when the run can reach ``deploy_stack : Deploy config files``.

    No tag at all runs every task. Otherwise a tag must select deploy_stack.
    A ``--skip-tags`` in the passthrough that names it turns the task off.
    """
    wanted = _tag_values([*(["--tags", tags] if tags else []), *passthrough], "--tags", "-t")
    if wanted and not wanted & _CONFIG_FILES_TAGS:
        return False
    return not _tag_values(passthrough, "--skip-tags") & _CONFIG_FILES_TAGS


@contextlib.contextmanager
def _config_files_root(cx: Context, reach: bool) -> Iterator[Path | None]:
    """The ``files/`` a plain deploy copies config files from, or None.

    ``bay up`` deploys from the ``files/`` of its scratch compile
    (:attr:`bay_cli.plan.Compiled.files_root`): the fleet's files/ at its
    commit plus each file a bay.toml mounts from beside it. A plain deploy
    uses the same compile, so a file in ``projects/<name>/`` reaches the box.
    The compile writes nothing into the fleet. The folder lives until the
    ``with`` ends, so keep it open through the playbook and the healthcheck.

    ``reach`` False (the tags skip deploy_stack) yields None and compiles
    nothing. A compile that fails stops the deploy: there is no fallback
    to the fleet's own ``files/``.
    """
    if not reach:
        yield None
        return
    from bay_cli import plan as planmod

    with planmod.compiled_fleet(cx, cwd=Path.cwd()) as comp:
        for note in [*comp.notes, *comp.uncommitted]:
            typer.echo(f"note: {note}", err=True)
        if comp.result is None:
            for line in comp.errors:
                typer.echo(line, err=True)
            raise BayError(
                f"compile failed with {len(comp.errors)} problem(s), nothing was deployed",
                hint="The deploy copies config files from the compiled fleet. Fix the "
                "problems above, or deploy only tags outside deploy_stack.",
            )
        yield comp.files_root


#: Short ansible-playbook options that take a value (``-lweb``, ``-e x=1``).
_SHORT_WITH_VALUE = frozenset("celtifuMT")
_LONG_WITH_VALUE = frozenset(
    "--" + name
    for name in (
        "become-method become-password-file become-user connection connection-password-file "
        "extra-vars forks inventory key-file limit module-path private-key scp-extra-args "
        "sftp-extra-args skip-tags ssh-common-args ssh-extra-args start-at-task tags timeout "
        "user vault-id vault-password-file"
    ).split()
)


def _passthrough_options(args: Sequence[str] | None) -> Iterator[str]:
    """Each option of an ansible passthrough as ``--long`` or ``-x``, without its value."""
    rest = iter(args or [])
    for arg in rest:
        if arg.startswith("--"):
            name, has_value, _ = arg.partition("=")
            if name == "--":
                continue
            yield name
            if not has_value and name in _LONG_WITH_VALUE:
                next(rest, None)
        elif arg.startswith("-"):
            for index, letter in enumerate(arg[1:], 1):
                yield f"-{letter}"
                if letter in _SHORT_WITH_VALUE:
                    if index == len(arg) - 1:
                        next(rest, None)  # the value is the next word
                    break


def _is_dry_run(args: list[str] | None) -> bool:
    """True when the Ansible passthrough asks for a check-mode run (``--check`` or ``-C``).

    ``-C`` also counts inside a short group (``-CD``). ``--diff`` alone is a
    real run.
    """
    return any(o in ("--check", "-C") for o in _passthrough_options(args))


#: Passthrough options that leave a part of the env out of a run, by tasks or by hosts.
_TASK_FILTERS = frozenset({"-t", "--tags", "--skip-tags", "--start-at-task", "--step"})
_HOST_FILTERS = frozenset({"-l", "--limit"})


def _fleet_gate(
    ctx: typer.Context,
    cx: Context,
    verb: str,
    env: str,
    *,
    offline: bool,
    allow_dirty: bool,
    allow_older_bay: bool = False,
) -> None:
    """Hold the run lock for the command and check the fleet against its remote.

    Here, not in :func:`_run_playbook`: ``bay up`` runs that too, and has its
    own claim. The lock is released when the command's context closes.

    A dry run (``--check`` or ``-C`` in the passthrough) fetches and refuses
    as a real run does, but pushes no local fleet commit.

    After the fetch, the fleet's Bay version floor (:func:`bay_cli.compat.require`):
    an older Bay stops (exit 45) unless ``allow_older_bay``. Nothing is written.
    """
    from bay_cli import compat, fleetsync

    for flag in ("--offline", "--allow-dirty", "--allow-older-bay"):
        if flag in (ctx.args or []):
            ctx.args = [a for a in ctx.args if a != flag]
            if flag == "--offline":
                offline = True
            elif flag == "--allow-dirty":
                allow_dirty = True
            else:
                allow_older_bay = True
    ctx.with_resource(fleetsync.run_lock(cx.fleet_root, verb, env))
    fleetsync.prepare_playbook(
        cx.fleet_root,
        verb=verb,
        offline=offline,
        allow_dirty=allow_dirty,
        dry_run=_is_dry_run(ctx.args),
    )
    compat.require(cx, allow_older=allow_older_bay)


def _show_headscale_onboarding(cx: Context) -> None:
    """Print first-deploy onboarding steps for headscale gateway."""
    marker = cx.fleet_root / ".first_deploy_done"
    if marker.exists():
        return

    # Read access gateway config
    gw_file = cx.env_file("all", "access_gateway.yml")
    if not gw_file.exists():
        return
    try:
        data = yaml.safe_load(gw_file.read_text())
    except (yaml.YAMLError, OSError):
        return
    if not isinstance(data, dict) or data.get("access_gateway") != "headscale":
        return

    hs_domain = data.get("headscale_domain", "hs.example.com")

    steps = (
        f"[bold]Headscale gateway deployed![/bold]\n"
        f"\n"
        f"  Quick-start: enroll your first device\n"
        f"\n"
        f"  1. Enroll a device:     [dim]bay gateway enroll[/dim]\n"
        f"  2. On your device:      [dim]tailscale up --login-server=https://{hs_domain} --authkey=KEY[/dim]\n"
        f"\n"
        f"  Or step by step:\n"
        f"  1. Create a user:       [dim]bay gateway add-user alice[/dim]\n"
        f"  2. Generate auth key:   [dim]bay gateway key alice[/dim]\n"
        f"  3. On your device:      [dim]tailscale up --login-server=https://{hs_domain} --authkey=KEY[/dim]\n"
        f"\n"
        f"  Manage nodes / users / keys (no admin UI):\n"
        f"  • [dim]bay gateway nodes[/dim]   [dim]bay gateway users[/dim]\n"
        f"\n"
        f"  Your VPN-protected services will be accessible once your device joins the tailnet."
    )

    console.console.print()
    console.console.print(Panel(steps, title="[bold]Headscale Setup[/bold]", expand=False))
    console.console.print()

    # Create marker to prevent repeat display
    try:
        marker.touch()
    except OSError:
        pass


def _read_stack_name(root: Path) -> str:
    """Read stack_name from consumer group_vars/all/main.yml."""
    main_yml = root / "group_vars" / "all" / "main.yml"
    if not main_yml.is_file():
        raise BayError("group_vars/all/main.yml not found")
    data = yaml.safe_load(main_yml.read_text())
    name = data.get("stack_name") if isinstance(data, dict) else None
    if not name:
        raise BayError("stack_name not defined in group_vars/all/main.yml")
    return str(name)


def _read_admin_user(root: Path) -> str:
    """Read admin_user from consumer group_vars/all/main.yml.

    This is the privileged unix account the framework provisions
    (`roles/users` writes its sudoers entry from the same var), so the CLI
    must not second-guess it. `admin-shell` used to hard-code the kept-argo
    account name,
    which meant a new consumer following `example/group_vars` — where the
    account is `bay-admin` — got an SSH session to an account that does not
    exist, with no hint as to why.

    The fallback stays the kept-argo account rather than the example's
    `bay-admin`:
    every existing consumer predates the rename, and a fallback that changed
    the account out from under them would be a worse bug than the one being
    fixed.
    """
    main_yml = root / "group_vars" / "all" / "main.yml"
    if main_yml.is_file():
        data = yaml.safe_load(main_yml.read_text())
        if isinstance(data, dict):
            user = data.get("admin_user")
            if user:
                return str(user)
    return "argo-admin"  # kept-argo: pre-1.0 default account on existing hosts


_RIG_CACHE_MAX_AGE = 3600  # 1 hour


def _consumer_ref(root: Path) -> str:
    """A ref that changes only when rig-relevant consumer config changes.

    Uses the last commit touching group_vars/hosts/files rather than the whole
    HEAD, so unrelated commits (docs, CI, app changes) don't force a full infra
    rerun. Over-triggers on any config change (safe — the rig is idempotent);
    never under-triggers (a stale skip is caught by the version/ref cache key)."""
    for git_args in (
        ["log", "-1", "--format=%h", "--", "group_vars", "hosts", "files"],
        ["rev-parse", "--short", "HEAD"],
    ):
        try:
            result = subprocess.run(
                ["git", *git_args], cwd=root, capture_output=True, text=True, check=True
            )
            ref = result.stdout.strip()
            if ref:
                return ref
        except (subprocess.CalledProcessError, FileNotFoundError):
            continue
    return "unknown"


_RIG_CACHE_NAME = ".rig-state-cache"


def _rig_cache_file(cache_dir: Path, env: str | None) -> Path:
    """One cache file per env. Without ``env``: the name that older releases wrote."""
    if env is None:
        return cache_dir / _RIG_CACHE_NAME
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", env)
    return cache_dir / f"{_RIG_CACHE_NAME}-{safe}"


def _read_rig_cache(
    cache_dir: Path, *, version: str, consumer_ref: str, env: str | None = None
) -> bool | None:
    """Cached rig decision, or None if stale/missing/computed-for-other-inputs.

    The cache is trusted only when it was computed for the SAME framework
    version and consumer_ref — so a consumer change or framework bump is a cache
    miss (forcing a fresh check), never a stale skip of a needed rig.

    Without ``env`` (the MCP runner) the answer covers every env with a fresh
    entry: True when one of them needs the rig."""
    if env is not None:
        return _read_rig_file(_rig_cache_file(cache_dir, env), version, consumer_ref)
    found = [
        choice
        for path in cache_dir.glob(f"{_RIG_CACHE_NAME}*")
        if (choice := _read_rig_file(path, version, consumer_ref)) is not None
    ]
    return any(found) if found else None


def _read_rig_file(cache_file: Path, version: str, consumer_ref: str) -> bool | None:
    from datetime import datetime, timezone

    if not cache_file.exists():
        return None
    try:
        data = json.loads(cache_file.read_text())
        if data.get("version") != version or data.get("consumer_ref") != consumer_ref:
            return None  # computed for different inputs — re-check
        checked_at = datetime.fromisoformat(data["checked_at"])
        age = (datetime.now(timezone.utc) - checked_at).total_seconds()
        if age > _RIG_CACHE_MAX_AGE:
            return None
        return data["rig_needed"]
    except (json.JSONDecodeError, KeyError, ValueError, OSError):
        return None


def _write_rig_cache(
    cache_dir: Path,
    rig_needed: bool,
    *,
    version: str,
    consumer_ref: str,
    env: str | None = None,
) -> None:
    """Write rig state to cache, stamped with the inputs it was computed for."""
    from datetime import datetime, timezone

    cache_file = _rig_cache_file(cache_dir, env)
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        if env is not None:
            # The old shared file would still speak for the read without an env.
            _rig_cache_file(cache_dir, None).unlink(missing_ok=True)
        cache_file.write_text(json.dumps({
            "rig_needed": rig_needed,
            "version": version,
            "consumer_ref": consumer_ref,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }))
    except OSError:
        pass  # non-fatal


def _invalidate_rig_cache(cache_dir: Path, env: str | None = None) -> None:
    """Drop the cache so the next deploy re-checks (after a partial/tag deploy).

    Without ``env``, every env."""
    if env is None:
        files = list(cache_dir.glob(f"{_RIG_CACHE_NAME}*"))
    else:
        files = [_rig_cache_file(cache_dir, None), _rig_cache_file(cache_dir, env)]
    for cache_file in files:
        try:
            cache_file.unlink(missing_ok=True)
        except OSError:
            pass


def _record_rig_matched(bay_dir: Path, root: Path, env: str | None = None) -> None:
    """After a successful full/skip deploy the server matches the current inputs,
    so cache rig_needed=False — the next deploy correctly skips infra."""
    version = paths.read_installed_version(bay_dir) or "unknown"
    _write_rig_cache(
        cache_dir_for(root), False, version=version, consumer_ref=_consumer_ref(root), env=env
    )


def _check_rig_state(env: str, bay_dir: Path, root: Path) -> bool:
    """Check server rig state. Returns True if rig is needed."""
    version = paths.read_installed_version(bay_dir) or "unknown"
    consumer_ref = _consumer_ref(root)

    cached = _read_rig_cache(
        cache_dir_for(root), version=version, consumer_ref=consumer_ref, env=env
    )
    if cached is not None:
        console.info("Using cached rig state (< 1 hour old)")
        return cached

    result = _fetch_rig_state(env, bay_dir, root, current_version=version, current_ref=consumer_ref)
    _write_rig_cache(
        cache_dir_for(root), result, version=version, consumer_ref=consumer_ref, env=env
    )
    return result


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_ADHOC_HEADER_RE = re.compile(
    r"^(\S+) \| (SUCCESS|CHANGED|FAILED!?|UNREACHABLE!?)(?= \||\s*=>)"
)


def _split_adhoc_hosts(stdout: str) -> list[tuple[str, bool, str]]:
    """``(host, ran, output)`` for each host of an ansible ad-hoc run."""
    blocks: list[tuple[str, bool, list[str]]] = []
    for line in _ANSI_RE.sub("", stdout).splitlines():
        header = _ADHOC_HEADER_RE.match(line)
        if header:
            blocks.append((header[1], header[2] in ("SUCCESS", "CHANGED"), []))
        elif blocks:
            blocks[-1][2].append(line)
    return [(host, ran, "\n".join(body)) for host, ran, body in blocks]


def _fetch_rig_state(
    env: str, bay_dir: Path, root: Path, *, current_version: str, current_ref: str
) -> bool:
    """Fetch rig state from each host via SSH. Returns True if rig is needed.

    One host that is unreachable, has no readable state or differs is enough."""
    stack_name = _read_stack_name(root)
    rig_state_path = f"/opt/{stack_name}/.rig-state"

    # Fetch rig state from server
    try:
        result = _run_on_host(
            env,
            f"cat {_shell_arg(rig_state_path)} 2>/dev/null || echo '__MISSING__'",
            bay_dir=bay_dir,
            capture=True,
            check=False,
        )
        hosts = _split_adhoc_hosts(result.stdout)
    except Exception:
        return True  # Can't reach server or read state — rig needed

    if not hosts:
        return True  # No host answered

    for host, ran, body in hosts:
        if not ran:
            return True  # unreachable or failed
        try:
            state, _ = json.JSONDecoder().raw_decode(body.strip())
        except ValueError:
            return True  # No state file (first deploy) or a corrupt one
        if not isinstance(state, dict):
            return True

        # Compare framework version (computed by the caller)
        state_version = state.get("bay_version", "")
        if current_version != state_version:
            console.warning(
                f"Framework updated since last rig of {host} "
                f"({state_version} \u2192 {current_version})"
            )
            return True

        # Compare consumer config ref (rig-relevant inputs only — see _consumer_ref)
        state_ref = state.get("consumer_ref", "")
        if current_ref != state_ref:
            console.warning(
                f"Consumer config changed since last rig of {host} "
                f"({state_ref} \u2192 {current_ref})"
            )
            return True

    return False


def deploy(
    ctx: typer.Context,
    env: str = typer.Argument(..., help="Target environment (e.g., production)."),
    tags: Optional[str] = typer.Option(None, "--tags", "-t", help="Comma-separated Ansible tags."),
    region: Optional[str] = typer.Option(
        None,
        "--region",
        "-r",
        help="Target a region: a group under [<env>:children] (ansible --limit).",
    ),
    rig: bool = typer.Option(
        False,
        "--rig",
        help="Full deploy: include infrastructure roles (nftables, traefik, monitoring, backups).",
    ),
    skip_validate: bool = typer.Option(
        False,
        "--skip-validate",
        help="Skip pre-deploy validation (emergency use only).",
    ),
    skip_healthcheck: bool = typer.Option(
        False,
        "--skip-healthcheck",
        help="Skip the post-deploy HTTPS reachability audit.",
    ),
    check_token_scope: bool = typer.Option(
        False,
        "--check-token-scope",
        help=(
            "Probe the GitHub API for each remote-strategy service with "
            "build.token set. Verifies the token has sufficient scope. "
            "Opt-in only — makes outbound HTTPS calls to api.github.com."
        ),
    ),
    profile: bool = typer.Option(
        False,
        "--profile",
        help="Print per-task timings and a total runtime (ansible.posix profile_tasks + timer).",
    ),
    offline: bool = _OfflineOpt,
    allow_dirty: bool = _AllowDirtyOpt,
    allow_older_bay: bool = _AllowOlderBayOpt,
    log: LogOpt = None,
) -> None:
    """Deploy services to the target environment.

    Detects automatically whether infrastructure roles need to run (--rig
    forces them). Pre-deploy validation runs first; a post-deploy HTTPS
    reachability audit runs after. Extra args after `--` pass straight
    through to ansible-playbook.

    The fleet first: a fleet that is only behind its remote is pulled, one
    that is ahead is pushed first, and a diverged fleet, an unreachable
    remote or uncommitted files refuse (--offline, --allow-dirty). A dry run
    (-- --check) follows the same rules but pushes nothing. A fleet last
    deployed with a newer Bay refuses with exit 45 (bay_older;
    --allow-older-bay runs anyway).

    --log <file> appends the progress and the Ansible output to the file
    instead of the terminal, as in `bay up`.

    Config files come from a scratch compile, as in `bay up`: the committed
    fleet and the pinned project commits, also with --allow-dirty. A file
    beside a bay.toml ships too. A run whose tags skip deploy_stack does not
    compile. A compile that fails stops the deploy before the playbook.

    Put options BEFORE the environment argument \u2014 flags placed after it
    land in the ansible passthrough (known flags are rescued with a
    warning, unknown ones are forwarded).

    Tag-filtered deploys are partial: `--tags deploy_stack` does NOT
    refresh headscale split-DNS or the ACL policy on the control host.
    After changing VPN services, tailnet_proxies, or headscale_acl_policy,
    also deploy the headscale tag.

    Examples:

        bay deploy production
        bay deploy production --tags deploy_stack
        bay deploy production --tags headscale
        bay deploy --rig production
        bay deploy production --region eu
        bay deploy production -- --check --diff
        bay deploy production -- -e bay_reconciler_plan_only=true
    """
    route_command_output(ctx, take_log_option(ctx, log))
    cx = context_from(ctx)
    console.show_banner(cx, subtitle=f"Deploy \u2192 {env}")
    bay_dir, root = cx.framework_root, cx.fleet_root

    # Rescue flags swallowed by allow_interspersed_args=False
    rig, tags, skip_validate, region = _rescue_interspersed_args(
        ctx, rig=rig, tags=tags, skip_validate=skip_validate, region=region,
    )
    # Both of these are declared Typer options, but Click stops parsing at the
    # positional `env`, so anything placed after it lands in ctx.args instead.
    # They are filtered out of the ansible passthrough below either way — so an
    # unrescued flag is not forwarded anywhere, it is silently DROPPED. That is
    # the worst outcome for --check-token-scope in particular: the operator
    # asked for a token-scope check, saw a clean validation, and got no check.
    if "--skip-healthcheck" in (ctx.args or []):
        skip_healthcheck = True
    if "--check-token-scope" in (ctx.args or []):
        check_token_scope = True
    if "--profile" in (ctx.args or []):
        profile = True
    _fleet_gate(
        ctx,
        cx,
        "deploy",
        env,
        offline=offline,
        allow_dirty=allow_dirty,
        allow_older_bay=allow_older_bay,
    )

    _validate_env(env, root)
    limit = resolve_region_limit(cx, env, region)  # unknown region: stop here

    # ── Config files ─────────────────────────────────────────────────
    # deploy_stack copies them from the files/ of a scratch compile, as
    # `bay up` does, so a file beside a bay.toml reaches the box. Tags that
    # skip deploy_stack compile nothing. The folder lives until the command
    # ends: through the playbook and the healthcheck.
    files_root = ctx.with_resource(
        _config_files_root(cx, _reaches_config_files(tags, ctx.args or []))
    )

    # ── Rig state check ──────────────────────────────────────────────
    if not rig and not tags:
        rig_needed = _check_rig_state(env, bay_dir, root)
        if rig_needed:
            console.info("Infrastructure changes detected — running full deploy with rig")
            rig = True
        else:
            console.info("Infrastructure unchanged — skipping infra roles (use --rig to force)")

    # ── Pre-deploy validation ────────────────────────────────────────
    if skip_validate:
        console.warning("Skipping pre-deploy validation (--skip-validate)")
    else:
        from bay_cli.commands.validate import run_validation

        result = run_validation(
            root,
            env,
            bay_dir=bay_dir,
            show_banner=False,
            check_token_scope=check_token_scope,
            config_files_root=files_root,
        )

        if result.total_issues:
            console.console.print()
            console.error(
                f"Validation failed with {result.total_issues} "
                f"error{'s' if result.total_issues != 1 else ''} "
                f"-- fix the above or use --skip-validate to bypass"
            )
            raise typer.Exit(code=1)

        console.console.print()

    # _rig_mode: controls whether infra roles run (true when --rig or --tags)
    # _rig_write: controls whether the rig state checkpoint is updated
    #   (only on full rig deploys — tag-filtered runs are partial)
    rig_mode = rig or bool(tags)
    options = set(_passthrough_options(ctx.args))
    tag_filtered = bool(tags) or bool(options & _TASK_FILTERS)
    # A run that leaves tasks or hosts out says nothing about the rig of the env.
    partial = tag_filtered or limit is not None or bool(options & _HOST_FILTERS)
    rig_write = rig and not tag_filtered
    extra_args = [a for a in (ctx.args or []) if a not in ("--", "--rig", "--skip-validate", "--skip-healthcheck", "--check-token-scope", "--profile")]
    # The deploy receipt on each box records which fleet and framework
    # commits this run came from (docs/deploy-receipt.md).
    from bay_cli import plan as planmod
    from bay_cli.receipts import deploy_extra_vars

    extra_args = [
        "-e", f"_rig_mode={'true' if rig_mode else 'false'}",
        "-e", f"_rig_write={'true' if rig_write else 'false'}",
        *deploy_extra_vars(cx),
        *planmod.config_files_vars(files_root),
    ] + extra_args

    if limit:
        extra_args = ["-l", limit] + extra_args

    # Each host hands its reconciler report to a fresh temporary directory
    # outside every working tree (never `<framework>/.reconcile-report/`,
    # which landed in the checkout). A fresh directory holds only this run's
    # reports, so a tags-filtered or aborted deploy finds none rather than a
    # stale touched list. Removed when the deploy is done.
    from bay_cli.healthcheck import new_report_dir, report_dir_vars

    report_dir = new_report_dir()
    extra_args = [*extra_args, *report_dir_vars(report_dir)]
    try:
        _run_playbook(cx, "deploy", env, tags, extra_args, profile=profile)
        _show_headscale_onboarding(cx)

        # ── Post-deploy reachability audit ────────────────────────────────
        # Skip under dry-run (--check / -C) so we don't probe real URLs for
        # a playbook that never mutated state. Also skip if tags filter
        # excluded deploy_stack — there's nothing meaningful to probe.
        is_dry_run = _is_dry_run(ctx.args)
        tags_exclude_deploy = tags is not None and "deploy_stack" not in (tags or "")

        # ── Refresh rig-state cache (S9) ─────────────────────────────────────
        # The deploy succeeded (a failure would have raised). After a full,
        # non-dry deploy the rig of every host of the env matches the current
        # inputs — a rig deploy just wrote .rig-state, a rig-skip deploy already
        # matched — so record that and the next deploy of this env skips infra.
        # After a partial one, invalidate so the next run re-checks from scratch.
        if not is_dry_run:
            if partial:
                _invalidate_rig_cache(cache_dir_for(root), env)
            else:
                _record_rig_matched(bay_dir, root, env)

        if skip_healthcheck:
            console.info("Skipping post-deploy healthcheck (--skip-healthcheck).")
        elif is_dry_run:
            console.info("Skipping post-deploy healthcheck (dry-run mode).")
        elif tags_exclude_deploy:
            console.info(
                f"Skipping post-deploy healthcheck (--tags={tags} did not include deploy_stack)."
            )
        elif not (root / "group_vars" / "all" / "services.yml").is_file():
            console.info(
                "Skipping post-deploy healthcheck (no group_vars/all/services.yml yet)."
            )
        else:
            _run_post_deploy_healthcheck(env, root, bay_dir, report_dir=report_dir)
    finally:
        shutil.rmtree(report_dir, ignore_errors=True)


def _run_post_deploy_healthcheck(
    env: str,
    root: Path,
    bay_dir: Path,
    *,
    report_dir: Path | None = None,
    groups: set[str] | None = None,
) -> None:
    """Post-deploy reachability audit. Probes every public service's
    `domains:` with HTTPS GET in parallel and reports status. Does not
    exit the deploy non-zero — the deploy itself already succeeded, and
    we don't want a transient 502 on an unrelated service to fail-out
    an otherwise-good rollout. Failures are reported loudly with a
    `docker logs` hint so the operator sees them.

    ``groups`` (a limited ``bay up``) keeps only the services placed on
    those groups (``regions``); a service with no ``regions`` runs on every
    box, so it stays."""
    from bay_cli.config import StackConfig
    from bay_cli.healthcheck import (
        read_touched_services,
        render_results,
        run_healthcheck,
    )

    cfg = StackConfig(root)
    services = cfg.get_services()
    if groups is not None:
        services = {
            name: svc
            for name, svc in services.items()
            if not (svc or {}).get("regions") or set((svc or {}).get("regions") or []) & groups
        }
    if not services:
        return

    console.console.print()
    console.header("Post-deploy Healthcheck")

    results = run_healthcheck(
        services, include_vpn=False, region_vars=cfg.resolve_region_vars(env)
    )
    if not results:
        console.info("No public services with domains — nothing to probe.")
        return

    touched = read_touched_services(bay_dir, report_dir=report_dir)
    if touched is None:
        console.info(
            "No reconciler report for this run — showing every service "
            "ungrouped. (Expected under --check, a tags-filtered deploy, or a "
            "server still on an older framework.)"
        )

    render_results(
        results,
        headline="Deploy succeeded, but users may see outages.",
        touched=touched,
    )


def _region_extra_args(
    cx: Context, region: str | None, env: str, base_args: list[str]
) -> list[str]:
    limit = resolve_region_limit(cx, env, region)
    if limit is None:
        return list(base_args)
    return ["-l", limit] + list(base_args)


def provision(
    ctx: typer.Context,
    env: str = typer.Argument(..., help="Target environment (e.g., production)."),
    tags: Optional[str] = typer.Option(None, "--tags", "-t", help="Comma-separated Ansible tags."),
    region: Optional[str] = typer.Option(
        None, "--region", "-r", help="Target a region: a group under [<env>:children]."
    ),
    profile: bool = typer.Option(
        False,
        "--profile",
        help="Print per-task timings and a total runtime (ansible.posix profile_tasks + timer).",
    ),
    offline: bool = _OfflineOpt,
    allow_dirty: bool = _AllowDirtyOpt,
    allow_older_bay: bool = _AllowOlderBayOpt,
    log: LogOpt = None,
) -> None:
    """Provision and harden a server (base OS, users, firewall, Docker).

    Run once for new servers, and again after changing provisioning-level
    config (vpn_allowed_ips, netplan, sshd hardening, CrowdSec). Extra args
    after `--` pass through to ansible-playbook.

    Note: the netplan tag intentionally fails when connecting over the
    tailnet \u2014 a safety assertion rejects netplan_address != ansible_host.

    The fleet is checked first, as for bay deploy (--offline, --allow-dirty,
    --allow-older-bay). --log <file> appends the progress and the Ansible
    output to the file instead of the terminal, as in `bay up`.

    Examples:

        bay provision production
        bay provision production --tags nftables,crowdsec
        bay provision eu -- --check --diff
    """
    route_command_output(ctx, take_log_option(ctx, log))
    cx = context_from(ctx)
    console.show_banner(cx, subtitle=f"Provision \u2192 {env}")
    _, tags, _, region = _rescue_interspersed_args(ctx, tags=tags, region=region)
    # `--profile` after the positional env lands in ctx.args: promote it, and
    # strip it either way so it is never forwarded to ansible-playbook.
    if "--profile" in (ctx.args or []):
        profile = True
    _fleet_gate(
        ctx,
        cx,
        "provision",
        env,
        offline=offline,
        allow_dirty=allow_dirty,
        allow_older_bay=allow_older_bay,
    )
    passthrough = [a for a in (ctx.args or []) if a != "--profile"]
    extra_args = _region_extra_args(cx, region, env, passthrough)
    _run_playbook(cx, "provision", env, tags, extra_args, profile=profile)


def restore(
    ctx: typer.Context,
    env: str = typer.Argument(..., help="Target environment (e.g., production)."),
    tags: Optional[str] = typer.Option(None, "--tags", "-t", help="Comma-separated Ansible tags."),
    region: Optional[str] = typer.Option(
        None, "--region", "-r", help="Target a region: a group under [<env>:children]."
    ),
) -> None:
    """Run the restore playbook directly (low-level).

    Prefer `bay backup restore <env> <accessory>` \u2014 it lists
    snapshots, prompts for confirmation, and passes the right variables.
    This command runs the playbook as-is and expects them as extra args.

    Examples:

        bay backup restore production postgres
        bay restore production -- -e accessory=postgres -e confirm=yes
    """
    cx = context_from(ctx)
    console.show_banner(cx, subtitle=f"Restore \u2192 {env}")
    _, tags, _, region = _rescue_interspersed_args(ctx, tags=tags, region=region)
    extra_args = _region_extra_args(cx, region, env, ctx.args)
    _run_playbook(cx, "restore", env, tags, extra_args, skip_git_health=True)


# ── Runtime helpers (logs, restart) ──────────────────────────────────


def _run_on_host(
    env: str,
    cmd: str,
    *,
    bay_dir: Path,
    capture: bool = True,
    message: str = "",
    check: bool = True,
    limit: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a command on the target host via ansible ad-hoc."""
    uv_cmd = ansible._uv_run_cmd(bay_dir)
    full_cmd = [
        *uv_cmd,
        "ansible", env,
        "-m", "ansible.builtin.shell",
        "-a", cmd,
        "--become",
    ]
    if limit:
        full_cmd.extend(["--limit", limit])
    return runner.run(
        full_cmd,
        capture=capture,
        message=message,
        env=ansible._collections_env(bay_dir),
        check=check,
    )


def _validate_service_name(name: str, root: Path) -> None:
    """Validate that a service or accessory exists in services.yml."""
    from bay_cli.config import StackConfig

    cfg = StackConfig(root)
    if cfg.get_service(name) is not None:
        return

    available = sorted(
        list(cfg.get_services().keys()) + list(cfg.get_accessories().keys())
    )
    hint = f"Available: {', '.join(available)}" if available else None
    raise BayError(
        f"Service '{name}' not found in services.yml",
        code=BayError.not_found("service", name).code,
        hint=hint,
    )


def _resolve_target_host(cx: Context, region: str | None) -> str | None:
    """Resolve the ansible --limit host for a given region.

    For single-server setups returns None (no limit needed).
    For multi-region with --region, returns the host IP for that region.
    """
    if region is None:
        return None

    inventory = cx.inventory("production")
    if not inventory.exists():
        return None

    text = inventory.read_text()
    if "[production:children]" not in text:
        return None

    # Parse children groups
    children: list[str] = []
    in_children = False
    for line in text.splitlines():
        line = line.strip()
        if line == "[production:children]":
            in_children = True
            continue
        if in_children:
            if line.startswith("["):
                break
            if line and not line.startswith("#"):
                children.append(line)

    # Map each child group to its first host
    groups: dict[str, str] = {}
    current_group: str | None = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            current_group = line[1:-1].split(":")[0]
            continue
        if current_group and current_group in children and line and not line.startswith("#"):
            if current_group not in groups:
                groups[current_group] = line.split()[0]

    return groups.get(region)


def resolve_region_limit(cx: Context, env: str, region: str | None) -> str | None:
    """The ansible ``--limit`` for ``--region``: all hosts of the region.

    The group name, or the host name when the group holds one host. The host
    name stays exact when two inventory files use the same group name.

    None without a region. A name that is not a child group of ``env`` raises,
    because no limit would mean every host. :func:`_resolve_target_host` stays
    for callers that need one host, or None for an unknown name.
    """
    if region is None:
        return None
    known = secrets_check.child_groups(cx.fleet_root, env)
    if region in known:
        inventory = secrets_check.inventory_for(cx.fleet_root, env)
        assert inventory is not None  # `known` came from it
        hosts, children = secrets_check.read_inventory(inventory)
        below = secrets_check.group_tree(children, region)
        members = list(dict.fromkeys(h for group in below for h in hosts.get(group, [])))
        return members[0] if len(members) == 1 else region
    hint = (
        f"Regions of {env}: {', '.join(known)}"
        if known
        else f"{env} has no regions. Leave out --region."
    )
    raise BayError(f"Unknown region '{region}' for env '{env}'", field="region", hint=hint)


def _all_service_names(root: Path) -> list[str]:
    """Return sorted list of all service and accessory names."""
    from bay_cli.config import StackConfig

    cfg = StackConfig(root)
    return sorted(
        list(cfg.get_services().keys()) + list(cfg.get_accessories().keys())
    )


# ── logs command ─────────────────────────────────────────────────────


# Date-shaped --since (YYYY-MM-DD) implies archive search,
# which requires --path. Duration-shaped values like `1h`, `30m`, `2d`
# still forward to `docker logs --since` as originally shipped.
_DATE_SINCE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Everything `--since` may hold. Both are matched with `fullmatch`, so no shell
# metacharacter, quote, space or newline can get through.
_DURATION_SINCE_RE = re.compile(r"(?:[0-9]{1,9}(?:\.[0-9]{1,9})?(?:ns|us|ms|s|m|h|d)){1,8}")
_TIMESTAMP_SINCE_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"(?:T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,9})?)?(?:Z|[+-][0-9]{2}:[0-9]{2})?)?"
)


def _validate_since(since: str) -> str:
    """Return `since` if it is a Docker duration or an RFC 3339 date/time, else raise."""
    if _DURATION_SINCE_RE.fullmatch(since) or _TIMESTAMP_SINCE_RE.fullmatch(since):
        return since
    raise BayError(
        f"Invalid --since value {since!r}",
        field="since",
        hint="Use a duration (30m, 2h, 1h30m) or an RFC 3339 time (2026-04-20T10:00:00Z).",
    )


def _is_date_shaped(since: str) -> bool:
    """Return True if --since looks like a calendar date (YYYY-MM-DD).

    Date-shaped values belong to the archive-search path and
    require --path. Anything else is treated as a docker-logs duration.
    """
    return bool(_DATE_SINCE_RE.match(since))


def _archive_path_for(stack_name: str, service: str) -> str:
    """Return the on-host archive directory for a service.

    This is the single source of truth for the path convention —
    any other code that derives it (future --scrub, docs, debugbot
    banner) must call this helper so renames propagate atomically
    (see the split-surface lesson).
    """
    return f"/opt/{stack_name}/logs/services/{service}/"


def _operator_identity() -> str:
    """Return the operator's git user.email for audit-line bookkeeping.

    Falls back to 'unknown' when git is unavailable or the email isn't
    configured. Used by `--scrub` to populate the `operator=` field in
    the `.prune-log` audit entry.
    """
    try:
        result = subprocess.run(
            ["git", "config", "--get", "user.email"],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
        email = result.stdout.strip()
        return email or "unknown"
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
        return "unknown"


_SCRUB_MARKER = "__BAY_SCRUB__"


def _scrub_count_matches(
    env: str,
    bay_dir: Path,
    stack_name: str,
    service: str,
    pattern: str,
    limit: Optional[str],
    *,
    problems: list[str] | None = None,
    matched: set[str] | None = None,
) -> dict[str, int]:
    """Dry-run: run grep/zgrep on each host and return {"host: filename": count}.

    Does NOT touch any file or the archiver timer. Safe to call in
    dry-run mode. ``problems`` gets one line for each host or file that could
    not be searched, so a zero is only a zero when it is empty. ``matched``
    gets the hosts that have at least one matching line.
    """
    log_dir = _archive_path_for(stack_name, service).rstrip("/")
    directory, regex = _shell_arg(log_dir), _shell_arg(pattern)
    # The marker says that the scan ran, also on a host without the folder.
    # grep returns 1 on zero matches and 2 or more when it could not search.
    # Same files and same -a as scrub-logs.sh: rotation without compression
    # leaves a plain <date>.log, and a NUL byte must not make a log binary.
    snippet = (
        f"printf '{_SCRUB_MARKER}\\n'; "
        f"[ -d {directory} ] || exit 0; cd {directory} || exit 1; "
        f"for f in live.log [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].log *.log.gz; do "
        f"  [ -e \"$f\" ] || continue; "
        f"  if [ \"${{f##*.}}\" = \"gz\" ]; then "
        f"    n=$(zgrep -a -cE -- {regex} \"$f\" 2>/dev/null); rc=$?; "
        f"  else "
        f"    n=$(grep -a -cE -- {regex} \"$f\" 2>/dev/null); rc=$?; "
        f"  fi; "
        f"  if [ \"$rc\" -gt 1 ]; then n=error; fi; "
        f"  printf '%s\\t%s\\n' \"$f\" \"$n\"; "
        f"done"
    )
    result = _run_on_host(env, snippet, bay_dir=bay_dir, capture=True, limit=limit, check=False)
    problems = problems if problems is not None else []
    counts: dict[str, int] = {}
    hosts = _split_adhoc_hosts(result.stdout)
    if not hosts:
        problems.append("no host answered")
    for host, ran, body in hosts:
        lines = [line.strip() for line in body.splitlines()]
        if not ran or _SCRUB_MARKER not in lines:
            problems.append(f"{host}: unreachable, or the search failed")
            continue
        for line in lines[lines.index(_SCRUB_MARKER) + 1 :]:
            name, tab, value = line.partition("\t")
            if not tab:
                continue
            try:
                count = int(value)
            except ValueError:
                problems.append(f"{host}: cannot search {name}")
                continue
            counts[f"{host}: {name}"] = count
            if count and matched is not None:
                matched.add(host)
    return counts


def _print_scrub_dry_run_report(
    service: str,
    pattern: str,
    archive_dir: str,
    counts: dict[str, int],
    problems: Sequence[str] = (),
) -> int:
    """Print the dry-run preview. Returns total matches."""
    total = sum(counts.values())
    console.header(f"Scrub preview — {service}")
    console.info(f"  Archive: {archive_dir}")
    console.info(f"  Pattern: {pattern}")
    console.console.print()
    for problem in problems:
        console.error(problem)
    if not counts:
        if not problems:
            console.info("  (no archive files found on host — nothing to scrub)")
        return 0
    # Filter to files with matches + a zero-count summary row for the rest.
    affected = [(f, n) for f, n in sorted(counts.items()) if n > 0]
    unaffected = sum(1 for n in counts.values() if n == 0)
    if affected:
        for name, n in affected:
            console.console.print(f"  [yellow]~[/yellow] {name:<30s} {n} matching line(s)")
    else:
        console.info("  (pattern did not match any lines in the files that were read)")
    if unaffected:
        console.console.print(f"  [dim]({unaffected} file(s) scanned, no matches)[/dim]")
    console.console.print()
    if total > 0 and not problems:
        console.warning(
            f"{total} line(s) would be removed. Re-run with --yes to execute."
        )
    return total


def _scrub_execute(
    env: str,
    bay_dir: Path,
    stack_name: str,
    service: str,
    pattern: str,
    operator: str,
    limit: Optional[str],
) -> None:
    """Execute scrub on the host.

    Invokes the `scrub-logs.sh` script deployed by the log_archive
    role. The script:
      - does `systemctl stop bay-logarchive@<svc>.timer` before touching live.log
      - filters matching lines out of live.log and every .log.gz
      - recomputes `.sha256` sidecars for modified archives
      - appends one `.prune-log` entry per modified file with `reason=scrub`
      - has a `trap EXIT` cleanup that restarts the archiver timer
        whether or not the scrub succeeded

    The literal strings `stop bay-logarchive`, `reason=scrub`, and the
    `trap`/`cleanup` pattern live in the deployed script — kept in sync
    with the comments here so the split-surface lesson applies (if
    the path convention changes, both sides must update together).
    """
    stack_dir = f"/opt/{stack_name}"
    args = [f"{stack_dir}/bin/scrub-logs.sh", service, stack_dir, pattern, operator]
    cmd = " ".join(_shell_arg(a) for a in args)
    _run_on_host(env, cmd, bay_dir=bay_dir, capture=False, limit=limit)


def _print_archive_zcat_hint(archive_dir: str, since: str) -> None:
    """Print an educational zcat pipeline for archive search since a date.

    Dry-run only — the script does NOT execute anything. Operators
    copy-paste and refine for their own grep patterns. Uses awk's
    lexicographic timestamp compare on the first field because every
    archived line begins with an RFC 3339 UTC timestamp (ADR-002).
    """
    console.console.print(f"# Archive path: {archive_dir}")
    console.console.print(f"# To search archives since {since}, run:")
    console.console.print(f"zcat {archive_dir}*.log.gz \\")
    console.console.print(f"  | awk -v since='{since}' '$1 >= since' \\")
    console.console.print("  | grep 'your-pattern'")
    console.console.print(
        "# Lines in the archive are Docker-prepended RFC 3339 timestamps;"
    )
    console.console.print(
        "# field $1 is the timestamp, so `awk '$1 >= <YYYY-MM-DD>'` filters cleanly."
    )


def logs(
    ctx: typer.Context,
    service: str = typer.Argument(..., help="Service or accessory name."),
    follow: bool = typer.Option(False, "--follow", "-f", help="Follow log output."),
    tail: int = typer.Option(100, "--tail", "-n", help="Number of lines to show from the end."),
    since: Optional[str] = typer.Option(
        None,
        "--since",
        help=(
            "Show logs since duration (e.g., 1h, 30m, 2d) via `docker logs --since`. "
            "Date-shaped values (YYYY-MM-DD) require --path and produce an archive-search hint."
        ),
    ),
    path: bool = typer.Option(
        False,
        "--path",
        "-p",
        help=(
            "Print the on-host archive directory for the service and exit "
            "(no SSH). Combine with --since YYYY-MM-DD to print a zcat "
            "pipeline dry-run."
        ),
    ),
    scrub: bool = typer.Option(
        False,
        "--scrub",
        help=(
            "GDPR erasure: remove lines matching --pattern from live.log and "
            "all rotated .log.gz archives. Requires --pattern. Prints a "
            "dry-run preview by default; add --yes to execute."
        ),
    ),
    pattern: Optional[str] = typer.Option(
        None,
        "--pattern",
        help="Regex pattern for --scrub (ERE; passed to `grep -E`).",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Confirm --scrub destructive operation. Required to actually modify files.",
    ),
    env: str = typer.Option("production", "--env", "-e", help="Target environment."),
    region: Optional[str] = typer.Option(None, "--region", "-r", help="Target a specific region."),
) -> None:
    """Show container logs for a service, or operate on its log archive.

    Modes:

        (default)   forward to `docker logs` on the target host
        --path      print the on-host archive directory and exit (no SSH)
        --scrub     GDPR erasure from live.log + rotated .log.gz archives;
                    prints a dry-run preview, add --yes to execute

    Only names from services.yml are accepted. Rig containers (traefik,
    headscale, bay-webhook, zot) are framework plumbing, not services —
    use `ssh debugbot@<host> "sudo bay-docker-ro logs <name>"` for those, or
    `bay gateway status` for headscale health.

    Date-shaped --since values (YYYY-MM-DD) address the archive and require
    --path; durations (1h, 30m, 2d) forward to `docker logs --since`.

    Examples:

        bay logs myapp --tail 200
        bay logs myapp -f
        bay logs myapp --since 2h
        bay logs myapp --path --since 2026-04-20
        bay logs myapp --scrub --pattern 'user@example\\.com'
        bay logs myapp --scrub --pattern 'user@example\\.com' --yes
    """
    cx = context_from(ctx)
    bay_dir, root = cx.framework_root, cx.fleet_root

    _validate_env(env, root)
    _validate_service_name(service, root)
    if since:
        since = _validate_since(since)

    # ── --path: archive helper mode ───────────────────────────────────
    if path:
        stack_name = _read_stack_name(root)
        archive_dir = _archive_path_for(stack_name, service)

        if since:
            _print_archive_zcat_hint(archive_dir, since)
        else:
            # Raw path, no trailing newline — composable with `cd $(...)`.
            import sys

            sys.stdout.write(archive_dir)
            sys.stdout.flush()
        return

    # ── --scrub: GDPR erasure mode ─────────────────────────────────────
    if scrub:
        if not pattern:
            console.error("--scrub requires --pattern '<regex>'")
            raise typer.Exit(code=1)

        stack_name = _read_stack_name(root)
        archive_dir = _archive_path_for(stack_name, service)
        limit = resolve_region_limit(cx, env, region)

        # Always show the dry-run preview first. Execution is gated on --yes
        # so an operator types `--scrub ... --pattern X` to see what WOULD be
        # removed, then re-runs with `--yes` once the preview checks out.
        problems: list[str] = []
        matched: set[str] = set()
        counts = _scrub_count_matches(
            env, bay_dir, stack_name, service, pattern, limit, problems=problems, matched=matched
        )
        total = _print_scrub_dry_run_report(service, pattern, archive_dir, counts, problems)

        if problems:
            console.error("The search is not complete. No file was changed.")
            raise typer.Exit(code=1)

        if not yes:
            # Dry-run mode ends here. Exit 0 — no files touched.
            return

        if total == 0:
            console.info("Nothing to scrub — exiting without touching the archive.")
            return

        # Execution path. The deployed scrub-logs.sh does `systemctl stop
        # bay-logarchive@<svc>.timer` before touching live.log and uses a
        # trap EXIT cleanup block to guarantee the archiver timer is
        # restarted even if the scrub errors out. Each affected file gets
        # a reason=scrub audit line in .prune-log.
        operator = _operator_identity()
        # Only the hosts with matches: the script fails on a host without the folder.
        limit = ",".join(sorted(matched)) or limit
        try:
            _scrub_execute(env, bay_dir, stack_name, service, pattern, operator, limit)
        finally:
            # Defense in depth: if _scrub_execute raises for any reason
            # after the host script's trap fired, issue an explicit restart
            # from the controller side too. No-ops if the timer is already
            # up. Swallow all errors — this is a best-effort cleanup.
            try:
                _run_on_host(
                    env,
                    f"systemctl start {_shell_arg(f'bay-logarchive@{service}.timer')}",
                    bay_dir=bay_dir,
                    capture=True,
                    limit=limit,
                    check=False,
                )
            except Exception:  # noqa: BLE001
                pass

        console.success(f"Scrubbed {total} line(s) from {service} archive.")
        return

    # ── date-shaped --since without --path: exit 1 with hint ─────────
    if since and _is_date_shaped(since):
        console.error(
            f"--since '{since}' looks like a date. Archive search requires --path. "
            f"Try:  bay logs {service} --path --since {since}"
        )
        raise typer.Exit(code=1)

    # ── default: forward to `docker logs` on the target host ─────────
    limit = resolve_region_limit(cx, env, region)

    parts = ["docker", "logs"]
    parts.extend(["--tail", str(tail)])
    if follow:
        parts.append("--follow")
    if since:
        parts.extend(["--since", since])
    parts.append(service)

    cmd = " ".join(_shell_arg(p) for p in parts)

    _run_on_host(
        env,
        cmd,
        bay_dir=bay_dir,
        capture=False,
        limit=limit,
    )


# ── restart command ──────────────────────────────────────────────────


def restart(
    ctx: typer.Context,
    service: Optional[list[str]] = typer.Argument(None, help="Service(s) to restart. Omit to restart all."),
    env: str = typer.Option("production", "--env", "-e", help="Target environment."),
    region: Optional[str] = typer.Option(None, "--region", "-r", help="Target a specific region."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation for restart-all."),
) -> None:
    """Restart service containers without a full deploy.

    Uses `docker restart`, which reuses the EXISTING container — changed
    config, env files, images, and labels are NOT picked up. To apply
    config changes, run `bay deploy <env> --tags deploy_stack`
    (recreates changed containers) instead.

    Only names from services.yml are accepted; rig containers (traefik,
    headscale, bay-webhook, zot) are not restartable here. Omitting the
    service restarts everything (with confirmation).

    Examples:

        bay restart myapp
        bay restart myapp worker --env production
        bay restart --yes
    """
    cx = context_from(ctx)
    bay_dir, root = cx.framework_root, cx.fleet_root

    _validate_env(env, root)

    limit = resolve_region_limit(cx, env, region)

    # Resolve service list
    services = service or []

    if not services:
        # Restart all — requires confirmation
        all_names = _all_service_names(root)
        if not all_names:
            console.warning("No services found in services.yml")
            return

        if not yes and not console.is_yes_mode():
            console.header(f"Restart all services ({env})")
            for name in all_names:
                console.info(f"  {name}")
            console.console.print()
            typer.confirm("Restart all services?", abort=True)
        services = all_names
    else:
        # Validate each named service
        for name in services:
            _validate_service_name(name, root)

    console.show_banner(cx, subtitle=f"Restart \u2192 {env}")

    # Build docker restart command (direct container, no Compose)
    parts = ["docker", "restart"]
    parts.extend(services)

    cmd = " ".join(_shell_arg(p) for p in parts)

    _run_on_host(
        env,
        cmd,
        bay_dir=bay_dir,
        capture=False,
        limit=limit,
    )

    restarted = services if services else _all_service_names(root)
    console.success(f"Restarted: {', '.join(restarted)}")


def admin_shell(
    ctx: typer.Context,
    host: str = typer.Argument(
        ...,
        help="Target host: region name (e.g. 'eu'), inventory name, or IP.",
    ),
    env: str = typer.Option("production", "--env", "-e", help="Target environment."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the escalation confirmation."),
) -> None:
    """Open an SSH session as the configured admin user on the named host.

    The account comes from `admin_user` in group_vars/all/main.yml — the same
    var `roles/users` provisions the account from.

    Resolves `host` from the active inventory: a region name maps to that
    region's first host, a hostname/IP is used as-is. Replaces the
    DEVOPS_SSH_USER dance for privileged operations. For read-only debugging
    prefer `ssh debugbot@<host>`.

    Examples:

        bay admin-shell eu
        bay admin-shell 203.0.113.10 --yes
    """
    cx = context_from(ctx)
    root = cx.fleet_root
    _validate_env(env, root)

    target_ip = _resolve_target_host(cx, host)
    if target_ip is None:
        target_ip = host

    admin_user = _read_admin_user(root)

    if not yes and not console.is_yes_mode():
        console.warning(
            f"This opens a privileged session on {target_ip} as {admin_user}."
        )
        typer.confirm("Continue?", abort=True)

    cmd = ["ssh", "--", f"{admin_user}@{target_ip}"]
    import os
    env_override = dict(os.environ)
    env_override["DEVOPS_SSH_USER"] = admin_user
    subprocess.run(cmd, env=env_override, check=False)
