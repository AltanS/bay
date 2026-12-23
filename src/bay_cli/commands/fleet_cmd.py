"""`bay fleet`: create, clone, link and list the fleets on this machine.

A fleet lives at ``~/.config/bay/fleets/<name>``, as a directory or as a link
to a checkout made with ``bay fleet link``. Every other command finds it with
``--fleet <path>``, ``BAY_FLEET=<path>`` or ``BAY_FLEET_NAME=<name>``. A
command also finds the fleet you stand in.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import tomllib
from pathlib import Path
from typing import Annotated

import typer

from bay_cli import ansible as _ansible
from bay_cli import console, runner
from bay_cli.context import FLEET_ENV, FLEET_NAME_ENV, fleets_root
from bay_cli.errors import BayError, ErrorCode
from bay_cli.fleet import FLEET_FILE

app = typer.Typer(help="Create, clone, link and list the fleets on this machine.", no_args_is_help=True)

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*\Z")

_FLEET_TEMPLATE = """\
# {file}: the fleet file. You edit it by hand; `bay compile` reads it.
# Change the values below to match your boxes, then run `bay compile`.

name = "{name}"
default_box = "main"
default_domain = "{domain}"

[boxes.main]
env = "production"
"""

_SCAFFOLD_FLEET_TEMPLATE = """\
# {file}: the fleet file. You edit it by hand; `bay compile` reads it.
# Change the values below to match your boxes, then run `bay compile`.

name = "{name}"
format = 2
default_box = "main"
default_domain = "{domain}"
primary_env = "production"

[boxes.main]
env = "production"
"""

_SCAFFOLD_HOSTS = """\
[production]
# Replace this documentation IP (RFC 5737) with your server's IP address.
# `bay validate` warns until you replace it.
main ansible_host=203.0.113.10
"""

_SCAFFOLD_ALL_MAIN = """\
---
# Core fleet configuration (applies to all environments)

# Default SSH user for provisioned servers.
# On a fresh server where this user does not exist yet, `bay provision`
# automatically falls back to root.
ansible_user: bay-admin

admin_user: bay-admin
app_user: bay
app_user_group: bay

docker_users:
  - "{{{{ admin_user }}}}"
  - "{{{{ app_user }}}}"

stack_name: {name}
stack_dir: "/opt/{{{{ stack_name }}}}"
docker_compose_file: "{{{{ stack_dir }}}}/docker-compose.yml"
"""

_SCAFFOLD_ACCESS_GATEWAY = """\
---
# Access gateway backend: none | wireguard | headscale
# Start with `none` for a zero-friction first deploy (all services public).
# Switch to `headscale` or `wireguard` when you need tailnet/VPN-only services.
# See docs/networking.md.
access_gateway: none
"""

_SCAFFOLD_SECURITY = """\
---
# Host hardening & CrowdSec settings.
# Disable fail2ban so geerlingguy.security and crowdsec do not fight on provision.
security_fail2ban_enabled: false
security_autoupdate_enabled: false

# Add your admin/VPN exit CIDRs before provisioning so CrowdSec never locks you out.
crowdsec_trusted_ips: []
"""

_SCAFFOLD_USERS = """\
---
# User accounts and SSH public keys (required by `bay provision`).
# Replace the placeholder below with your SSH public key or GitHub keys URL before provisioning.
users:
  - name: "{{ admin_user }}"
    groups:
      - sudo
      - ssh-access
      - docker
    keys:
      - https://github.com/CHANGE-ME.keys

  - name: "{{ app_user }}"
    groups:
      - "{{ app_user_group }}"
      - docker
    keys: []
"""

_SCAFFOLD_PROD_MAIN = """\
---
# Production-specific overrides.
# Keep alert_recipients in group_vars/all/alerts.yml, not here.
"""

_SCAFFOLD_PROD_DOMAINS = """\
---
# Production domain configuration
domain_base: {domain}

# Let's Encrypt ACME email (required for automatic HTTPS certificates).
# Replace the placeholder before deploying; `bay validate` checks this.
letsencrypt_email: "{email}"
"""

_SCAFFOLD_PROD_SECRETS = """\
---
# Vault-encrypted secrets for production.
# Manage with:
#   bay vault edit production
#   bay vault set production <KEY>
secrets: {}
"""

_SCAFFOLD_PATHS = [
    FLEET_FILE,
    ".gitignore",
    "hosts/production",
    "group_vars/all/main.yml",
    "group_vars/all/access_gateway.yml",
    "group_vars/all/security.yml",
    "group_vars/all/users.yml",
    "group_vars/production/main.yml",
    "group_vars/production/domains.yml",
    "group_vars/production/secrets.yml",
]


_FIRST_COMMIT = "bay: fleet init"

_GITIGNORE = """\
# Caches of fleet state that Bay keeps per fleet. Never commit them.
.bay-cache/
# The ansible-vault password. Never commit it.
.vault_pass
"""


def _check_name(name: str) -> None:
    if not _NAME_RE.match(name):
        raise BayError(
            f"'{name}' is not a fleet name",
            hint="Use lowercase letters, digits and hyphens, and start with a letter or digit.",
            code=ErrorCode.VALIDATION_ERROR,
        )


def _write_vault_pass(dest: Path) -> Path:
    """Create a random ``.vault_pass`` with mode ``0600``."""
    vault_pass = dest / ".vault_pass"
    fd = os.open(vault_pass, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(secrets.token_urlsafe(32) + "\n")
    finally:
        os.chmod(vault_pass, 0o600)
    return vault_pass


def _encrypt_secrets(secrets_file: Path, vault_pass: Path) -> bool:
    """Encrypt ``secrets_file`` in place with ``vault_pass``. Returns True on success."""
    try:
        proc = subprocess.run(
            [
                _ansible.tool("ansible-vault"),
                "encrypt",
                "--vault-password-file",
                str(vault_pass),
                str(secrets_file),
            ],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _write_scaffold(dest: Path, *, name: str, domain: str, email: str) -> bool:
    """Populate a ready-to-validate fleet skeleton under ``dest``.

    Returns True when ``group_vars/production/secrets.yml`` was encrypted in place.
    """
    (dest / "hosts").mkdir(parents=True, exist_ok=True)
    (dest / "group_vars" / "all").mkdir(parents=True, exist_ok=True)
    (dest / "group_vars" / "production").mkdir(parents=True, exist_ok=True)

    (dest / FLEET_FILE).write_text(
        _SCAFFOLD_FLEET_TEMPLATE.format(file=FLEET_FILE, name=name, domain=domain)
    )
    (dest / ".gitignore").write_text(_GITIGNORE)
    (dest / "hosts" / "production").write_text(_SCAFFOLD_HOSTS)
    (dest / "group_vars" / "all" / "main.yml").write_text(_SCAFFOLD_ALL_MAIN.format(name=name))
    (dest / "group_vars" / "all" / "access_gateway.yml").write_text(_SCAFFOLD_ACCESS_GATEWAY)
    (dest / "group_vars" / "all" / "security.yml").write_text(_SCAFFOLD_SECURITY)
    (dest / "group_vars" / "all" / "users.yml").write_text(_SCAFFOLD_USERS)
    (dest / "group_vars" / "production" / "main.yml").write_text(_SCAFFOLD_PROD_MAIN)
    (dest / "group_vars" / "production" / "domains.yml").write_text(
        _SCAFFOLD_PROD_DOMAINS.format(domain=domain, email=email)
    )
    secrets_file = dest / "group_vars" / "production" / "secrets.yml"
    secrets_file.write_text(_SCAFFOLD_PROD_SECRETS)

    vault_pass = _write_vault_pass(dest)
    encrypted = _encrypt_secrets(secrets_file, vault_pass)
    if not encrypted:
        console.warning(
            "Could not encrypt group_vars/production/secrets.yml automatically. "
            "Run: bay vault encrypt production"
        )
    return encrypted


def _first_commit(dest: Path, paths: list[str] | None = None) -> None:
    """``git init``, then commit the initial fleet files. A failure leaves the fleet and warns."""
    to_add = paths if paths is not None else [FLEET_FILE, ".gitignore"]
    try:
        runner.run(["git", "init", "--quiet", str(dest)])
    except (BayError, OSError, subprocess.SubprocessError):
        console.warning("git init failed. The fleet is created, but it is not a git repo yet.")
        return
    try:
        runner.run(["git", "-C", str(dest), "add", *to_add])
        runner.run(["git", "-C", str(dest), "commit", "--quiet", "-m", _FIRST_COMMIT])
    except (BayError, OSError, subprocess.SubprocessError):
        joined = " ".join(to_add)
        console.warning(
            "The first commit failed (for example, git has no user name or email). "
            "The fleet is created. Run: "
            f'git -C {dest} add {joined} && git -C {dest} commit -m "{_FIRST_COMMIT}"'
        )


def _warn_vault_pass_not_ignored(dest: Path) -> None:
    """A cloned fleet may not ignore ``.vault_pass``. Say so, so the password is never committed."""
    try:
        done = subprocess.run(
            ["git", "-C", str(dest), "check-ignore", "-q", ".vault_pass"],
            capture_output=True,
            check=False,
        )
    except OSError:
        return
    if done.returncode == 1:
        console.warning(
            f".vault_pass is not in the .gitignore of {dest}. "
            "Add the line `.vault_pass` so the vault password is never committed."
        )


def _how_to_pick(name: str, path: Path) -> list[str]:
    return [
        "Pick this fleet in one of three ways:",
        f"  1. export {FLEET_NAME_ENV}={name}",
        f"  2. export {FLEET_ENV}={path}",
        f"  3. bay --fleet {path} <command>",
    ]


@app.command("init")
def init(
    name: Annotated[str, typer.Argument(help="Fleet name. Becomes the directory name.")],
    from_url: Annotated[
        str | None,
        typer.Option("--from", help="Clone the fleet from this git URL instead of creating it."),
    ] = None,
    scaffold: Annotated[
        bool,
        typer.Option(
            "--scaffold",
            help="Create a ready-to-validate fleet skeleton (hosts/, group_vars/, access_gateway: none, and a random .vault_pass).",
        ),
    ] = False,
    domain: Annotated[
        str,
        typer.Option(
            "--domain",
            help="Default domain written into bay.fleet.toml (and domains.yml with --scaffold).",
        ),
    ] = "example.com",
    email: Annotated[
        str,
        typer.Option(
            "--email",
            help="Let's Encrypt ACME email written into group_vars/production/domains.yml (used with --scaffold).",
        ),
    ] = "CHANGE-ME@example.com",
) -> None:
    """Create a fleet at ~/.config/bay/fleets/<name>, or clone one with --from.

    A new fleet gets a minimal bay.fleet.toml, a .gitignore that holds
    .vault_pass, and a git repo with the first commit ("bay: fleet init").
    Pass --scaffold to also write hosts/production, group_vars/ (with
    access_gateway: none for a zero-friction first deploy), an encrypted
    secrets.yml, and a random 0600 .vault_pass.

    Examples:

        bay fleet init prod
        bay fleet init prod --scaffold --domain example.com --email ops@example.com
        bay fleet init prod --from git@example.com:team/fleet.git
    """
    _check_name(name)
    if from_url is not None and scaffold:
        raise BayError(
            "--scaffold cannot be combined with --from",
            hint="Drop --scaffold when cloning an existing fleet.",
            code=ErrorCode.VALIDATION_ERROR,
        )
    dest = fleets_root() / name
    if dest.exists():
        raise BayError(
            f"fleet '{name}' already exists at {dest}",
            hint="Pick another name, or remove the directory first.",
            code=ErrorCode.CONFLICT,
        )
    dest.parent.mkdir(parents=True, exist_ok=True)

    encrypted_secrets = False
    if from_url is not None:
        runner.run(["git", "clone", from_url, str(dest)], message=f"Cloning {from_url}...")
        if not (dest / FLEET_FILE).is_file():
            console.warning(f"{FLEET_FILE} is not in the clone. Check that this is a fleet repo.")
        _warn_vault_pass_not_ignored(dest)
    elif scaffold:
        dest.mkdir()
        encrypted_secrets = _write_scaffold(dest, name=name, domain=domain, email=email)
        _first_commit(dest, _SCAFFOLD_PATHS)
    else:
        dest.mkdir()
        (dest / FLEET_FILE).write_text(
            _FLEET_TEMPLATE.format(file=FLEET_FILE, name=name, domain=domain)
        )
        (dest / ".gitignore").write_text(_GITIGNORE)
        _first_commit(dest)

    if console.is_json_mode():
        payload: dict[str, object] = {
            "name": name,
            "path": str(dest),
            "cloned": from_url is not None,
            "scaffolded": scaffold,
        }
        if scaffold:
            payload["encrypted_secrets"] = encrypted_secrets
        console.emit_result(payload, command="fleet init")
        return
    console.success(f"Fleet '{name}' is ready: {dest}")
    for line in _how_to_pick(name, dest):
        console.info(line)
    if scaffold:
        console.info(
            "Next: set your server IP in hosts/production, add your SSH key in "
            "group_vars/all/users.yml, set letsencrypt_email in "
            "group_vars/production/domains.yml, then run `bay validate`."
        )


def _fleet_name_in(path: Path) -> str:
    """``name`` of the ``bay.fleet.toml`` in ``path``. Raises BayError when there is none."""
    fleet_file = path / FLEET_FILE
    if not fleet_file.is_file():
        raise BayError(
            f"{path} is not a fleet: it has no {FLEET_FILE}",
            hint="Pass the fleet folder, or cd into it and run `bay fleet link`.",
            code=ErrorCode.VALIDATION_ERROR,
        )
    try:
        name = tomllib.loads(fleet_file.read_text()).get("name")
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise BayError(
            f"cannot read {fleet_file}: {exc}", code=ErrorCode.VALIDATION_ERROR
        ) from None
    if not isinstance(name, str) or not name:
        raise BayError(
            f"{fleet_file} has no name",
            hint='Add a line such as name = "myfleet" at the top of the file.',
            code=ErrorCode.VALIDATION_ERROR,
        )
    return name


@app.command("link")
def link(
    path: Annotated[
        Path | None,
        typer.Argument(help="The fleet folder. Default: the working directory."),
    ] = None,
) -> None:
    """Link a fleet checkout into ~/.config/bay/fleets/<name>.

    The name is the `name` in the bay.fleet.toml of the folder. The link points
    to the real folder, so BAY_FLEET_NAME=<name> finds it. Bay never replaces an
    entry that exists: remove it by hand first.

    Examples:

        bay fleet link ~/projects/my-fleet
        cd ~/projects/my-fleet && bay fleet link
    """
    target = (path if path is not None else Path.cwd()).expanduser().resolve()
    if not target.is_dir():
        raise BayError(
            f"{target} is not a directory",
            hint="Pass the folder that holds bay.fleet.toml.",
            code=ErrorCode.VALIDATION_ERROR,
        )
    name = _fleet_name_in(target)
    _check_name(name)
    entry = fleets_root() / name

    already = False
    if os.path.lexists(entry):
        if entry.is_symlink() and entry.resolve() == target:
            already = True
        elif entry.is_symlink():
            raise BayError(
                f"fleet '{name}' is already linked to {entry.resolve()}, not {target}",
                hint=f"Remove the link ({entry}) by hand if you want to move it.",
                code=ErrorCode.CONFLICT,
            )
        else:
            raise BayError(
                f"fleet '{name}' already exists at {entry} and is not a link",
                hint="Bay does not replace it. Move or remove that folder by hand first.",
                code=ErrorCode.CONFLICT,
            )
    else:
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.symlink_to(target, target_is_directory=True)

    if console.is_json_mode():
        console.emit_result(
            {"name": name, "link": str(entry), "path": str(target), "already_linked": already},
            command="fleet link",
        )
        return
    if already:
        console.success(f"Fleet '{name}' is already linked: {entry} -> {target}")
        return
    console.success(f"Linked fleet '{name}': {entry} -> {target}")
    console.info(f"Pick it with: export {FLEET_NAME_ENV}={name}")


@app.command("ls")
def ls() -> None:
    """List the fleets in ~/.config/bay/fleets.

    Examples:

        bay fleet ls
    """
    root = fleets_root()
    found = sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []
    rows = [
        {
            "name": p.name,
            "path": str(p),
            # Where a linked fleet really lives. None for a plain directory.
            "real_path": str(p.resolve()) if p.is_symlink() else None,
            "has_fleet_file": (p / FLEET_FILE).is_file(),
        }
        for p in found
    ]
    if console.is_json_mode():
        console.emit_result({"root": str(root), "fleets": rows}, command="fleet ls")
        return
    if not rows:
        console.info(f"No fleets in {root}.")
        console.info("Create one with: bay fleet init <name>")
        return
    for row in rows:
        mark = "" if row["has_fleet_file"] else f"  (no {FLEET_FILE})"
        where = f"{row['path']} -> {row['real_path']}" if row["real_path"] else row["path"]
        # soft_wrap: Rich would word-wrap a long path with real newlines, which breaks
        # copy-paste and scripts. One logical line leaves the display to the terminal.
        console.console.print(f"  {row['name']}  {where}{mark}", soft_wrap=True, markup=False)


@app.command("validate")
def validate(
    ctx: typer.Context,
    path: Annotated[
        Path | None,
        typer.Argument(help="The bay.fleet.toml file to check."),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option(
            "--json",
            help='Print {"ok": bool, "violations": [{"path", "message", ...}]}.',
        ),
    ] = False,
) -> None:
    """Check a standalone bay.fleet.toml file; print one line per violation.

    Reads only that file: no fleet checkout, inventory, vault or network.
    Honors global ``--fleet`` / ``BAY_FLEET`` when no explicit path is given.
    Exit 0 and no output when the file is valid; otherwise one line per
    violation and exit 1.

    Examples:

        bay fleet validate
        bay --fleet /path/to/fleet fleet validate --json
        bay fleet validate path/to/bay.fleet.toml --json
    """
    from bay_cli import fleet as _fleet
    from bay_cli.context import FLEET_ENV, GlobalOptions

    target = path
    if target is None:
        opts = ctx.obj if isinstance(ctx.obj, GlobalOptions) else None
        fleet_override = opts.fleet if opts is not None else None
        if fleet_override is None:
            env_val = os.environ.get(FLEET_ENV, "").strip()
            if env_val:
                fleet_override = Path(env_val)
        target = (
            fleet_override.expanduser() / FLEET_FILE
            if fleet_override is not None
            else Path(FLEET_FILE)
        )

    violations = _fleet.validate_fleet_file(target)
    if console.want_json(json_output):
        typer.echo(
            json.dumps(
                {"ok": not violations, "violations": [v.to_dict() for v in violations]},
                indent=2,
            )
        )
    else:
        for v in violations:
            typer.echo(str(v))
    if violations:
        raise typer.Exit(1)

