"""No test reaches the operator's real home folder (the guard in conftest.py)."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from bay_cli import agent_skill, context

ROOT = Path(__file__).resolve().parent.parent

# Read at collection, before any function fixture: what a session fixture sees.
_AT_COLLECTION = dict(os.environ)

_HOST_ENV = (
    "XDG_CONFIG_HOME",
    "BAY_FLEET",
    "BAY_FLEET_NAME",
    *(h.home_env for h in agent_skill.HARNESSES if h.home_env),
)
_SENTINEL_TEST = "test_a_run_leaves_the_invoking_home_untouched"


def _below(path: str | Path, folder: str | Path) -> bool:
    return Path(path).resolve().is_relative_to(Path(folder).resolve())


def test_every_config_path_is_below_a_temp_home() -> None:
    home = Path.home()
    assert _below(home, tempfile.gettempdir())
    paths = [context.fleets_root(), agent_skill.manifest_path()]
    paths += [harness.skill_file() for harness in agent_skill.HARNESSES]
    for path in paths:
        assert _below(path, home), path


def test_the_host_variables_are_gone_at_import_and_in_each_test() -> None:
    for name in _HOST_ENV:
        assert name not in _AT_COLLECTION, name
        assert name not in os.environ, name
    session_home = Path(_AT_COLLECTION["HOME"])
    assert session_home.name.startswith("bay-test-home-")
    assert Path.home() != session_home
    assert not _below(_AT_COLLECTION["UV_CACHE_DIR"], session_home)


def test_a_run_leaves_the_invoking_home_untouched(tmp_path: Path) -> None:
    """A child pytest run gets a sentinel for every place a test could write to.

    It also runs the two checks above, with every harness variable set, so a new
    harness that conftest.py does not delete fails here.
    """
    sentinel = tmp_path / "sentinel"
    (sentinel / "home").mkdir(parents=True)
    (sentinel / "xdg").mkdir()
    env = dict(os.environ)
    env.pop("PYTEST_ADDOPTS", None)
    env.update({name: str(sentinel / name.lower()) for name in _HOST_ENV})
    env.update(HOME=str(sentinel / "home"), XDG_CONFIG_HOME=str(sentinel / "xdg"), BAY_FLEET_NAME="sentinel")

    result = subprocess.run(
        [
            sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
            "tests/test_self_and_fleet.py", "tests/test_home_isolation.py",
            "--deselect", f"tests/test_home_isolation.py::{_SENTINEL_TEST}",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert sorted(p.relative_to(sentinel).as_posix() for p in sentinel.rglob("*")) == ["home", "xdg"]
