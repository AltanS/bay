"""Suite-wide pytest configuration.

CLI help-text assertions (e.g. `assert "--path" in result.output`) are
environment-dependent in a way that isn't about terminal *width*: Typer's
`rich_utils` forces ANSI rendering whenever `GITHUB_ACTIONS` (or
`FORCE_COLOR`/`PY_COLORS`) is set in the environment — see
`typer.rich_utils.FORCE_TERMINAL` — regardless of whether stdout is a real
tty. GitHub Actions runners always export `GITHUB_ACTIONS=true`, so CI
renders `--help` output with Rich's option/negative-option highlighter,
which splits a flag like `--path` into two separately-styled spans
(`-` then `-path`) joined by escape codes. The escape codes land *between*
the characters, so a plain `"--path" in result.output` substring check
fails even though the flag is right there, rendered — this reproduces
locally with `GITHUB_ACTIONS=true uv run pytest ...` regardless of
`COLUMNS`. Pinning terminal width does not fix it.

Typer ships its own escape hatch for this (`_TYPER_FORCE_DISABLE_TERMINAL`,
read once at import time by `typer.rich_utils`), so we set it here, as
early as possible, before any test module can import `bay_cli` (and
transitively `typer.rich_utils`). This makes `CliRunner` help output
plain text everywhere — locally and in CI alike — so help-text assertions
stop depending on the invoking environment.

No test may reach the operator's real home folder. The CLI writes fleets and
``skills.json`` below ``$XDG_CONFIG_HOME/bay`` and skill files into the agent
harness folders, and ``XDG_CONFIG_HOME`` and the harness variables win over
``HOME``. So ``HOME`` points at a temp folder and those variables are deleted,
twice: at import (for session fixtures, subprocesses and ``monkeypatch.undo()``)
and before each test (so no state goes from one test to the next).
``XDG_CONFIG_HOME`` is deleted, not set, because a fixture that overrides only
``HOME`` expects ``$HOME/.config``.
"""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile

os.environ.setdefault("_TYPER_FORCE_DISABLE_TERMINAL", "1")

# The harness names are those of bay_cli.agent_skill.HARNESSES, spelled out so that
# nothing imports bay_cli here. tests/test_home_isolation.py fails when one is missing.
_HOST_ENV = (
    "XDG_CONFIG_HOME",
    "BAY_FLEET",
    "BAY_FLEET_NAME",
    "AGENTS_HOME",
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
    "CURSOR_CONFIG_DIR",
    "GEMINI_CLI_HOME",
    "OPENCODE_CONFIG_DIR",
    "PI_CODING_AGENT_DIR",
    "WINDSURF_CONFIG_DIR",
)

# Pin the uv cache before HOME moves, so `uv` in a test does not start with an empty one.
os.environ.setdefault(
    "UV_CACHE_DIR",
    os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "uv"),
)
_SESSION_HOME = tempfile.mkdtemp(prefix="bay-test-home-")
atexit.register(shutil.rmtree, _SESSION_HOME, ignore_errors=True)
os.environ["HOME"] = _SESSION_HOME
for _name in _HOST_ENV:
    os.environ.pop(_name, None)
os.environ.setdefault("GIT_AUTHOR_NAME", "Bay Test")
os.environ.setdefault("GIT_AUTHOR_EMAIL", "bay-test@example.invalid")
os.environ.setdefault("GIT_COMMITTER_NAME", "Bay Test")
os.environ.setdefault("GIT_COMMITTER_EMAIL", "bay-test@example.invalid")


import pytest  # noqa: E402


def _reset_console_modes() -> None:
    from bay_cli.console import output

    output.set_json_mode(False)
    output.set_yes_mode(False)
    output._message_buffer.clear()


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path_factory, monkeypatch):
    """Each test starts with its own empty ``HOME`` and none of the host variables."""
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    for name in _HOST_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Bay Test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "bay-test@example.invalid")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Bay Test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "bay-test@example.invalid")


@pytest.fixture(autouse=True)
def _reset_console_state():
    """The root Typer callback sets JSON and yes mode on module globals.

    Nothing resets them after a CLI run, so a `--json` test would leak its
    mode into the next test on the same worker. Every test starts and ends
    with the defaults and an empty message buffer.
    """
    _reset_console_modes()
    yield
    _reset_console_modes()


@pytest.fixture(autouse=True)
def _forget_root_object():
    """The fleet line remembers the root object of the last CLI run (fleet_line.remember).

    A process runs one command, so that is right for the CLI. In a test process it
    would carry the `--fleet` of an earlier test into the next one, so every test
    starts and ends with nothing remembered.
    """
    from bay_cli import fleet_line

    fleet_line.remember(None)
    yield
    fleet_line.remember(None)


@pytest.fixture(autouse=True)
def _unbind_fleet():
    """`Context.resolve` binds the fleet for Ansible commands (bay_cli/ansible.py).

    That is process state, right for a CLI run and wrong across tests, so every
    test starts and ends unbound.
    """
    from bay_cli import ansible

    ansible.bind_fleet(None)
    yield
    ansible.bind_fleet(None)


@pytest.fixture(autouse=True)
def _no_gh_login(monkeypatch):
    """No test runs the real `gh` binary (2.28.0 reads the token of the gh login).

    The runner reports a missing `gh`, so the hook verbs fall back to the vault
    as on a machine with no gh. A test of the gh path passes its own runner or
    sets `github_webhook.gh_run` itself.
    """
    from bay_cli import github_webhook

    def no_gh(*_args, **_kwargs):
        raise FileNotFoundError("gh is not run in tests")

    monkeypatch.setattr(github_webhook, "gh_run", no_gh)
