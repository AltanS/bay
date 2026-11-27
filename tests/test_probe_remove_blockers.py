"""Probe: does `bay remove` block on steps that only leave with the project itself?

Verify-only. Each test PASSES when the suspected behaviour is real.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from test_plan_up import (  # noqa: F401  (fixtures)
    FakeBox,
    _git_identity,
    _remove_json,
    box,
    commit_all,
    do_up,
    edit_app,
    world,
)

BLOCKER_PREFIX = "the compile also changes what bay remove does not cover"


def _plan(world: dict[str, Path]) -> tuple[Any, dict]:
    result, plan = _remove_json(world, "webapp")
    print("EXIT", result.exit_code)
    print("STEPS", [(s["kind"], s["container"], s["action"]) for s in plan["steps"]])
    print("BLOCKERS", plan["blockers"])
    return result, plan


def test_control_remove_without_backed_up_volume_is_not_blocked(
    world: dict[str, Path], box: FakeBox
) -> None:
    do_up(world)
    result, plan = _plan(world)
    assert plan["blockers"] == []
    assert result.exit_code == 10 and plan["verdict"] == "approve"


def test_remove_with_volume_backup_false_is_not_blocked(
    world: dict[str, Path], box: FakeBox
) -> None:
    # The fixture already has `backup = false`; this restates the control for the volume.
    do_up(world)
    _, plan = _plan(world)
    assert "backup" not in str(plan["blockers"])
    assert plan["blockers"] == []


def test_remove_is_blocked_by_its_own_volume_backup(
    world: dict[str, Path], box: FakeBox
) -> None:
    edit_app(world, 'volume = "data"\nbackup = false\n', 'volume = "data"\n')
    do_up(world)
    result, plan = _plan(world)
    assert plan["verdict"] == "blocked" and result.exit_code == 20
    assert len(plan["blockers"]) == 1
    assert plan["blockers"][0].startswith(BLOCKER_PREFIX)
    assert "backup webapp update" in plan["blockers"][0]
    print("TEXT", plan["blockers"][0])


def test_remove_is_blocked_by_its_own_database_backup(
    world: dict[str, Path], box: FakeBox
) -> None:
    edit_app(
        world,
        "[deploy.production]",
        '[services.pg]\nimage = "postgres:17"\ninherit = false\n'
        '[services.pg.env]\nPOSTGRES_DB = "app"\n'
        '[services.pg.backup]\nmethod = "pg_dump"\n\n[deploy.production]',
    )
    do_up(world)
    result, plan = _plan(world)
    assert plan["verdict"] == "blocked" and result.exit_code == 20
    assert any(b.startswith(BLOCKER_PREFIX) for b in plan["blockers"])
    assert any("backup" in b for b in plan["blockers"])
    print("TEXT", plan["blockers"])


def test_remove_is_blocked_by_its_own_job(world: dict[str, Path], box: FakeBox) -> None:
    edit_app(
        world,
        "[deploy.production]",
        '[[jobs]]\nname = "cleanup"\nschedule = "0 2 * * *"\ncommand = "true"\n\n'
        "[deploy.production]",
    )
    do_up(world)
    result, plan = _plan(world)
    assert plan["verdict"] == "blocked" and result.exit_code == 20
    assert any("job" in b and BLOCKER_PREFIX in b for b in plan["blockers"])
    print("TEXT", plan["blockers"])


def test_remove_is_blocked_by_its_own_tailnet_host(
    world: dict[str, Path], box: FakeBox
) -> None:
    gv = world["fleet"] / "group_vars" / "production"
    (gv / "main.yml").write_text(
        "---\ntraefik_split_entrypoints: true\nnftables_tailnet_ip_guard: true\n"
    )
    fleet_toml = world["fleet"] / "bay.fleet.toml"
    fleet_toml.write_text(
        fleet_toml.read_text().replace(
            '[boxes.box-1]\nenv = "production"\n',
            '[boxes.box-1]\nenv = "production"\ntailnet_ip = "100.64.0.5"\n',
        )
    )
    commit_all(world["fleet"], "split")
    edit_app(
        world,
        'domain = "webapp.example.com"\n',
        'domain = "webapp.example.com"\ntailnet_hosts = ["admin.example.com"]\n',
    )
    do_up(world, reason="probe", force=True)
    result, plan = _plan(world)
    assert plan["verdict"] == "blocked" and result.exit_code == 20
    assert any("tailnet_host" in b for b in plan["blockers"])
    print("TEXT", plan["blockers"])


def test_advice_bay_up_first_cannot_clear_the_volume_backup_blocker(
    world: dict[str, Path], box: FakeBox
) -> None:
    """A second bay up changes nothing: the backup entry only leaves with the project."""
    from bay_cli import plan as planmod
    from test_plan_up import make

    edit_app(world, 'volume = "data"\nbackup = false\n', 'volume = "data"\n')
    do_up(world)
    assert not [s for s in make(world)["steps"] if s["kind"] == "backup"]  # up has nothing to do
    do_up(world)
    _, plan = _plan(world)
    assert plan["verdict"] == "blocked"
    assert planmod  # keep the import used


def test_only_way_out_is_backup_false_then_up_then_remove(
    world: dict[str, Path], box: FakeBox
) -> None:
    """Edit the app (backup = false), bay up (removes the timer), then bay remove works."""
    edit_app(world, 'volume = "data"\nbackup = false\n', 'volume = "data"\n')
    do_up(world)
    edit_app(world, 'volume = "data"\n', 'volume = "data"\nbackup = false\n')
    do_up(world)
    _, plan = _plan(world)
    assert plan["blockers"] == [] and plan["verdict"] == "approve"
