"""Vault management commands."""

from __future__ import annotations

import contextlib
import fcntl
import io
import os
import re
import shutil
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
import yaml

from bay_cli import ansible, console
from bay_cli.context import Context, context_from
from bay_cli.errors import BayError, ErrorCode

if TYPE_CHECKING:
    from bay_cli import fleetsync

app = typer.Typer(help="Manage encrypted secrets (ansible-vault).")


#: How long a vault write waits for another run on the same fleet. One write takes
#: seconds, so parallel ``bay vault set`` calls queue instead of failing.
LOCK_WAIT_SECONDS = 60.0


@contextlib.contextmanager
def _vault_lock(cx: Context, vault_file: Path, verb: str) -> Iterator[None]:
    """One writer at a time for a vault: read, change, write and commit in one hold.

    A git fleet takes the fleet's run lock, so a ``bay up`` is kept apart too. A
    fleet that is no git repo takes a ``flock`` on the folder of the vault file
    (the file itself is replaced by the write, so a lock on it would not hold).
    """
    from bay_cli import fleetsync

    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    with contextlib.ExitStack() as stack:
        while True:
            try:
                holder = stack.enter_context(fleetsync.run_lock(cx.fleet_root, verb))
                break
            except fleetsync.SyncError as exc:
                if exc.reason != fleetsync.REASON_BUSY or time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
        if holder is None:
            folder = vault_file.resolve().parent
            fd = os.open(folder if folder.is_dir() else cx.fleet_root, os.O_RDONLY)
            stack.callback(os.close, fd)
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise BayError(
                            f"another run is writing in {vault_file.parent}",
                            hint="Wait for that run to finish, then run the command again.",
                        ) from None
                    time.sleep(0.1)
        yield


def _temp_beside(vault_file: Path) -> Path:
    """An empty hidden file in the folder of the vault: Ansible does not load it."""
    fd, name = tempfile.mkstemp(prefix=f".{vault_file.name}.", suffix=".tmp", dir=vault_file.parent)
    os.close(fd)
    return Path(name)


def _yaml_problem(env: str, exc: Exception) -> BayError:
    """A YAML error of a decrypted vault, without its text: that quotes the bad line."""
    mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
    where = f" at line {mark.line + 1}" if mark is not None else ""
    return BayError.config(
        f"the decrypted vault of {env} is not valid YAML{where}; nothing was written",
        hint=f"Look at that line with: bay vault edit {env}",
    )


def _with_secret(text: str, env: str, key: str, value: str) -> str:
    """The vault YAML ``text`` with ``secrets.<key>`` set. Comments and the other lines stay.

    ruamel keeps the comments but writes YAML 1.2, and Ansible reads YAML 1.1:
    there a plain ``yes`` or ``012`` is not text. So the value is always quoted,
    and the result is read back the way Ansible reads it before it is used.
    """
    from ruamel.yaml import YAML
    from ruamel.yaml.comments import CommentedMap
    from ruamel.yaml.error import YAMLError as RuamelError
    from ruamel.yaml.scalarstring import DoubleQuotedScalarString

    rt = YAML()
    rt.preserve_quotes = True
    rt.width = 4096
    rt.explicit_start = re.search(r"^---\s*$", text, re.MULTILINE) is not None
    try:
        before = yaml.safe_load(text)
        data = rt.load(text)
    except (yaml.YAMLError, RuamelError) as exc:
        raise _yaml_problem(env, exc) from None
    head = ""
    if data is None:
        # Empty, or comments only: those lines stay above the new mapping.
        before, data, head = {}, CommentedMap(), text.rstrip()
        rt.explicit_start = False
    if not isinstance(data, dict) or not isinstance(data.get("secrets") or {}, dict):
        raise BayError.config(
            f"the vault of {env} must be a mapping with a `secrets:` mapping in it",
            hint=f"Correct it with: bay vault edit {env}",
        )
    if not data.get("secrets"):
        data["secrets"] = CommentedMap()
    # A usual name stays unquoted. `NO` or `1` is not text in YAML 1.1.
    plain = re.fullmatch(r"\w+", key) is not None and isinstance(yaml.safe_load(key), str)
    name = key if plain or key in data["secrets"] else DoubleQuotedScalarString(key)
    data["secrets"][name] = DoubleQuotedScalarString(value)

    buf = io.StringIO()
    rt.dump(data, buf)
    out = f"{head}\n{buf.getvalue()}" if head else buf.getvalue()
    wanted = {**before, "secrets": {**(before.get("secrets") or {}), key: value}}
    try:
        same = yaml.safe_load(out) == wanted
    except yaml.YAMLError:
        same = False
    if not same:
        raise BayError(
            f"Bay cannot change the vault of {env} without a change to another value; "
            "nothing was written",
            hint=f"Set it by hand with: bay vault edit {env}",
        )
    return out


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
    target = Path(_vault_file(cx, env, file))
    if not target.is_file():
        # ansible-vault says what is wrong.
        ansible.vault_cmd("edit", str(target), bay_dir=cx.framework_root)
        _finalize_vault_sync(cx, env, target, st, commit=commit, no_push=no_push)
        return

    # The editor can be open for a long time, so no lock is held then. It works on
    # a copy (encrypted), and only the write back is locked.
    real = target.resolve()
    copy = _temp_beside(real)
    edited = False
    try:
        original = real.read_bytes()
        copy.write_bytes(original)
        ansible.vault_cmd("edit", str(copy), bay_dir=cx.framework_root)
        edited = copy.read_bytes() != original
        with _vault_lock(cx, real, "vault edit"):
            if edited:
                if real.read_bytes() != original:
                    raise BayError(
                        f"{target} changed while the editor was open; your edit was not written",
                        code=ErrorCode.CONFLICT,
                        hint=f"Run `bay vault edit {env}` again.",
                    )
                shutil.copymode(real, copy)
                os.replace(copy, real)
            _finalize_vault_sync(cx, env, target, st, commit=commit, no_push=no_push)
    finally:
        if not edited:
            copy.unlink(missing_ok=True)
        elif copy.exists():
            # Not written (a newer vault, or a busy fleet): never throw the work away.
            console.warning(
                f"Your edit is kept, encrypted, in {copy}. Read it with "
                f"`bay vault view {env} --file {copy}`, and delete it when you are done."
            )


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

    Writes under the `secrets:` dict, creating it if missing. Comments in the
    file stay. Parallel runs wait for each other. Mind the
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
    bay_dir = cx.framework_root
    vault_file = Path(_vault_file(cx, env, None))

    # One hold from before the decrypt until the commit: a parallel run that read
    # the old vault would write it back without this key.
    with _vault_lock(cx, vault_file, "vault set"):
        st = _prepare_vault_sync(cx, offline=offline)
        if not vault_file.exists():
            raise BayError.config(
                f"Vault file not found: {vault_file}",
                hint=f"Create it with: bay vault edit {env}",
            )
        real = vault_file.resolve()
        # Temp file for the decrypted contents (0600, outside the fleet)
        tmp_fd, tmp_name = tempfile.mkstemp(suffix=".yml")
        os.close(tmp_fd)
        tmp_path = Path(tmp_name)
        sealed: Path | None = None
        try:
            ansible.vault_cmd(
                "decrypt",
                str(vault_file),
                bay_dir=bay_dir,
                output=str(tmp_path),
                capture=True,
                message=f"Decrypting vault for {env}...",
            )
            tmp_path.write_text(_with_secret(tmp_path.read_text(), env, key, value))

            # Encrypt beside the vault, then replace it in one step: a stop in
            # between leaves the old vault, never half a one.
            sealed = _temp_beside(real)
            ansible.vault_cmd(
                "encrypt",
                str(tmp_path),
                bay_dir=bay_dir,
                output=str(sealed),
                capture=True,
                message=f"Encrypting vault for {env}...",
            )
            if not sealed.is_file() or not sealed.stat().st_size:
                raise BayError("ansible-vault wrote nothing; the vault was not changed")
            shutil.copymode(real, sealed)
            os.replace(sealed, real)
            console.success(f"Set secret '{key}' in {vault_file}")
        finally:
            tmp_path.unlink(missing_ok=True)
            if sealed is not None:
                sealed.unlink(missing_ok=True)
        _finalize_vault_sync(cx, env, vault_file, st, commit=commit, no_push=no_push)
