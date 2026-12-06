"""Vault management commands."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
import yaml

from bay_cli import ansible, console
from bay_cli.context import Context, context_from
from bay_cli.errors import BayError

if TYPE_CHECKING:
    from bay_cli import fleetsync

app = typer.Typer(help="Manage encrypted secrets (ansible-vault).")


def _vault_file(cx: Context, env: str, file: str | None) -> str:
    if file:
        # Resolved here, against where the operator is: Ansible runs in the fleet.
        return str(Path(file).resolve())
    return str(cx.secrets_file(env))


def _prepare_vault_sync(cx: Context, *, offline: bool = False) -> fleetsync.State | None:
    """Check fleet git sync state before modifying a vault file.

    Non-git fleets return None. Diverged fleets are refused because encrypted
    vault files cannot be merged by hand. A fleet that is only behind its
    remote is fast-forwarded cleanly before editing.
    """
    from bay_cli import fleetsync

    if fleetsync.where(cx.fleet_root) == fleetsync.NOT_GIT:
        return None
    st = fleetsync.state(cx.fleet_root, fetch=not offline)
    if not st.is_git:
        return None
    if st.diverged:
        raise fleetsync.SyncError(
            fleetsync.diverged_message(st),
            reason=fleetsync.REASON_DIVERGED,
            next_cmd="bay fleet push",
        )
    if st.unreachable:
        console.warning(f"Fleet remote unreachable ({st.unreachable}); editing local vault only.")
    elif st.behind and not st.ahead and not st.not_toplevel:
        with fleetsync.run_lock(cx.fleet_root, "vault"):
            pulled = fleetsync.fast_forward(cx.fleet_root)
            console.info(pulled.line())
    return st


def _finalize_vault_sync(
    cx: Context,
    env: str,
    vault_file: Path,
    st: fleetsync.State | None,
    *,
    commit: bool,
    no_push: bool,
) -> None:
    """Commit/push the updated vault file with ``--commit``, or print a git reminder."""
    if st is None:
        return
    try:
        rel = vault_file.resolve().relative_to(cx.fleet_root.resolve())
    except ValueError:
        return
    from bay_cli import fleetsync, gitrepo

    dirty = gitrepo._out(cx.fleet_root, "status", "--porcelain=v1", "--", rel.as_posix())
    if not (dirty and dirty.strip()):
        return
    if commit:
        with fleetsync.run_lock(cx.fleet_root, "vault"):
            sha = gitrepo.commit_paths(cx.fleet_root, [vault_file], f"bay: update {env} vault")
            console.success(f"Committed {rel} ({sha[:12]})")
            if not no_push and not st.no_remote and not st.not_toplevel and st.upstream is not None:
                done = fleetsync.push_with_rebase(cx.fleet_root, attempts=1)
                if done.pushed:
                    console.success(f"Pushed fleet commit {sha[:12]} to {st.upstream}")
                else:
                    console.warning(
                        f"Vault commit {sha[:12]} was not pushed ({done.problem}); "
                        "run `bay fleet push`."
                    )
    else:
        console.info(
            f"Vault file {rel} has uncommitted changes in the fleet repo. "
            "Commit and push it (or pass --commit next time), then run `bay fleet push`."
        )


@app.command()
def edit(
    ctx: typer.Context,
    env: str = typer.Argument(..., help="Target environment."),
    file: str | None = typer.Option(None, "--file", "-f", help="Vault file path."),
    commit: Annotated[
        bool,
        typer.Option(
            "--commit",
            help="Commit (and push if remote) the updated vault file in the fleet repo.",
        ),
    ] = False,
    no_push: Annotated[
        bool,
        typer.Option("--no-push", help="With --commit: commit locally without pushing."),
    ] = False,
    offline: Annotated[
        bool,
        typer.Option("--offline", help="Skip fetching the fleet remote before editing."),
    ] = False,
) -> None:
    """Edit encrypted secrets in $EDITOR (decrypt, edit, re-encrypt).

    Secrets live under the `secrets:` dict. Key casing is a convention the
    framework relies on: UPPERCASE keys are container env vars (referenced
    from services.yml `env.secret:`), lowercase keys are consumed by
    framework roles (headscale_api_key, backup_restic_password, ...).
    Referencing a role secret by an UPPERCASE name silently resolves
    undefined.

    Examples:

        bay vault edit production
        bay vault edit eu --file group_vars/eu/secrets.yml
    """
    cx = context_from(ctx)
    st = _prepare_vault_sync(cx, offline=offline)
    target = _vault_file(cx, env, file)
    ansible.vault_cmd("edit", target, bay_dir=cx.framework_root)
    _finalize_vault_sync(cx, env, Path(target), st, commit=commit, no_push=no_push)


@app.command()
def view(
    ctx: typer.Context,
    env: str = typer.Argument(..., help="Target environment."),
    file: str | None = typer.Option(None, "--file", "-f", help="Vault file path."),
) -> None:
    """View encrypted secrets (read-only, no temp files).

    Examples:

        bay vault view production
    """
    cx = context_from(ctx)
    ansible.vault_cmd("view", _vault_file(cx, env, file), bay_dir=cx.framework_root)


@app.command()
def encrypt(
    ctx: typer.Context,
    env: str = typer.Argument(..., help="Target environment."),
    file: str | None = typer.Option(None, "--file", "-f", help="Vault file path."),
) -> None:
    """Encrypt a plaintext secrets file in place.

    Examples:

        bay vault encrypt production
    """
    cx = context_from(ctx)
    ansible.vault_cmd("encrypt", _vault_file(cx, env, file), bay_dir=cx.framework_root)


@app.command()
def decrypt(
    ctx: typer.Context,
    env: str = typer.Argument(..., help="Target environment."),
    file: str | None = typer.Option(None, "--file", "-f", help="Vault file path."),
) -> None:
    """Decrypt a secrets file in place — leaves PLAINTEXT on disk.

    Re-encrypt with `bay vault encrypt` before committing. For a
    read-only look use `bay vault view` instead.

    Examples:

        bay vault decrypt production
    """
    cx = context_from(ctx)
    ansible.vault_cmd("decrypt", _vault_file(cx, env, file), bay_dir=cx.framework_root)


def _normalise_stdin_value(raw: str) -> str:
    """Normalise a value read from stdin.

    A single-line value (exactly one trailing "\\n" and no other newline)
    has that trailing newline stripped, so `echo` and a heredoc both work.
    A multi-line value, such as a PEM key, is returned verbatim, including
    its terminating newline, because that newline is significant.
    """
    if raw.count("\n") == 1 and raw.endswith("\n"):
        value = raw[:-1]
        if value.endswith("\r"):
            value = value[:-1]
        return value
    return raw


@app.command("set")
def set_key(
    ctx: typer.Context,
    env: str = typer.Argument(..., help="Target environment."),
    key: str = typer.Argument(..., help="Secret key name."),
    value: str | None = typer.Argument(
        None,
        help="Secret value. OMIT IT and pipe the value on stdin instead.",
    ),
    commit: Annotated[
        bool,
        typer.Option(
            "--commit",
            help="Commit (and push if remote) the updated vault file in the fleet repo.",
        ),
    ] = False,
    no_push: Annotated[
        bool,
        typer.Option("--no-push", help="With --commit: commit locally without pushing."),
    ] = False,
    offline: Annotated[
        bool,
        typer.Option("--offline", help="Skip fetching the fleet remote before editing."),
    ] = False,
) -> None:
    """Set one secret key non-interactively (decrypt, modify, re-encrypt).

    Writes under the `secrets:` dict, creating it if missing. Mind the
    casing convention (see `bay vault edit --help`).

    Prefer stdin. A value passed as an argument lands in the operator's shell
    history and is readable in /proc/<pid>/cmdline by any local user for as
    long as the command runs. Omitting it reads the value from stdin. A
    single-line value has its one trailing newline stripped, so `echo` and a
    heredoc both work. A multi-line value, such as a PEM key, is stored
    verbatim, including its terminating newline, because that newline is
    significant. The positional form still works for one transition
    release.

    Examples:

        printf %s 's3cret' | bay vault set production POSTGRES_PASSWORD
        bay vault set production GITHUB_TOKEN < token.txt
        bay vault set production POSTGRES_PASSWORD 's3cret'   # deprecated
    """
    if value is None:
        if sys.stdin.isatty():
            raise BayError.config(
                "No value given and stdin is a terminal.",
                hint=(
                    f"Pipe the secret in: printf %s '<value>' | "
                    f"bay vault set {env} {key}"
                ),
            )
        value = _normalise_stdin_value(sys.stdin.read())
        if not value:
            raise BayError.config(
                "Empty value on stdin.",
                hint="Pipe the secret value in, or pass it as an argument.",
            )
    else:
        console.warning(
            "Passing the secret as an argument puts it in your shell history "
            "and in /proc/<pid>/cmdline. Pipe it on stdin instead."
        )

    cx = context_from(ctx)
    st = _prepare_vault_sync(cx, offline=offline)
    bay_dir = cx.framework_root
    vault_file = Path(_vault_file(cx, env, None))

    if not vault_file.exists():
        raise BayError.config(
            f"Vault file not found: {vault_file}",
            hint=f"Create it with: bay vault edit {env}",
        )

    # Create temp file for decrypted contents
    tmp_fd, tmp_name = tempfile.mkstemp(suffix=".yml")
    os.close(tmp_fd)
    tmp_path = Path(tmp_name)

    try:
        # Decrypt vault to temp file
        ansible.vault_cmd(
            "decrypt",
            str(vault_file),
            bay_dir=bay_dir,
            output=str(tmp_path),
            capture=True,
            message=f"Decrypting vault for {env}...",
        )

        # Read, modify, write
        data = yaml.safe_load(tmp_path.read_text()) or {}
        if "secrets" not in data:
            data["secrets"] = {}
        data["secrets"][key] = value
        tmp_path.write_text(yaml.dump(data, default_flow_style=False, sort_keys=False))

        # Re-encrypt back to original file
        ansible.vault_cmd(
            "encrypt",
            str(tmp_path),
            bay_dir=bay_dir,
            output=str(vault_file),
            capture=True,
            message=f"Encrypting vault for {env}...",
        )

        console.success(f"Set secret '{key}' in {vault_file}")
    finally:
        tmp_path.unlink(missing_ok=True)
    _finalize_vault_sync(cx, env, vault_file, st, commit=commit, no_push=no_push)
