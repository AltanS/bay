"""bay remove: the backup and job steps of the removed project leave with it (2.28.0).

Before 2.28.0 the compile without the project listed the volume backup, the database backup
and the scheduled jobs of the project as "changes that bay remove does not cover", and the
advice (apply that with bay up first) could not work: those entries leave the compiled file
only when the project leaves. A tailnet host still blocks, with advice that works.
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

from bay_cli import plan as planmod

BLOCKER_PREFIX = "the compile also changes what bay remove does not cover"
WITH_BACKUP = ('volume = "data"\nbackup = false\n', 'volume = "data"\n')
DB_BACKUP = (
    "[deploy.production]",
    '[services.pg]\nimage = "postgres:17"\ninherit = false\n'
    '[services.pg.env]\nPOSTGRES_DB = "app"\n'
    '[services.pg.backup]\nmethod = "pg_dump"\n\n[deploy.production]',
)
JOB = (
    "[deploy.production]",
    '[[jobs]]\nname = "cleanup"\nschedule = "0 2 * * *"\ncommand = "true"\n\n'
    "[deploy.production]",
)


def _plan(world: dict[str, Path]) -> tuple[Any, dict]:
    return _remove_json(world, "webapp")


def _kinds(plan: dict) -> list[tuple[str, str, str]]:
    return [(s["kind"], s["container"], s["action"]) for s in plan["steps"]]


def test_control_remove_without_backed_up_volume_is_not_blocked(
    world: dict[str, Path], box: FakeBox
) -> None:
    do_up(world)
    result, plan = _plan(world)
    assert plan["blockers"] == []
    assert result.exit_code == 10 and plan["verdict"] == "approve"
    assert _kinds(plan) == [("container", "webapp", "remove")]


def test_remove_with_its_own_volume_backup_is_removable(
    world: dict[str, Path], box: FakeBox
) -> None:
    edit_app(world, *WITH_BACKUP)
    do_up(world)
    result, plan = _plan(world)
    assert plan["blockers"] == []
    assert plan["verdict"] == "approve" and result.exit_code == 10
    assert _kinds(plan) == [("container", "webapp", "remove"), ("backup", "webapp", "update")]
    step = plan["steps"][1]
    assert step["risk"] == "safe" and step["project"] == "webapp"
    assert "volume backup of webapp-data removed" in step["reason"]
    assert "restic repo stays" in step["reason"]
    assert [s["id"] for s in plan["steps"]] == ["s1", "s2"]


def test_remove_with_its_own_database_backup_is_removable(
    world: dict[str, Path], box: FakeBox
) -> None:
    edit_app(world, *DB_BACKUP)
    do_up(world)
    result, plan = _plan(world)
    assert plan["blockers"] == []
    assert plan["verdict"] == "approve" and result.exit_code == 10
    backups = [s for s in plan["steps"] if s["kind"] == "backup"]
    assert [(s["container"], s["risk"]) for s in backups] == [("webapp-pg", "safe")]
    assert "database backup of webapp-pg removed" in backups[0]["reason"]
    assert "restic repo stays" in backups[0]["reason"]


def test_remove_with_its_own_job_is_removable(world: dict[str, Path], box: FakeBox) -> None:
    edit_app(world, *JOB)
    do_up(world)
    result, plan = _plan(world)
    assert plan["blockers"] == []
    assert plan["verdict"] == "approve" and result.exit_code == 10
    jobs = [s for s in plan["steps"] if s["kind"] == "job"]
    assert [(s["container"], s["action"], s["risk"], s["project"]) for s in jobs] == [
        ("webapp-job-cleanup", "remove", "safe", "webapp")
    ]
    assert "stops its timer" in jobs[0]["reason"] and "bay up" not in jobs[0]["reason"]


def test_remove_with_backup_and_job_together_is_removable(
    world: dict[str, Path], box: FakeBox
) -> None:
    edit_app(world, *WITH_BACKUP)
    edit_app(world, *JOB)
    do_up(world)
    result, plan = _plan(world)
    assert plan["blockers"] == [] and result.exit_code == 10
    assert sorted(s["kind"] for s in plan["steps"]) == ["backup", "container", "job"]


def test_remove_is_blocked_by_its_own_tailnet_host_with_the_right_hint(
    world: dict[str, Path], box: FakeBox
) -> None:
    _own_tailnet_host(world)
    result, plan = _plan(world)
    assert plan["verdict"] == "blocked" and result.exit_code == 20
    assert len(plan["blockers"]) == 1
    text = plan["blockers"][0]
    assert "admin.example.com" in text
    assert "remove tailnet_hosts from [deploy.<env>]" in text
    assert "run bay up (it removes the DNS record), then run bay remove again" in text
    assert "apply that with bay up first" not in text
    assert BLOCKER_PREFIX not in text


def test_tailnet_host_and_a_foreign_change_get_one_sentence_each(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    _own_tailnet_host(world)
    _add_to_diff(monkeypatch, [_step("backup", "update", "other-db", "other")])
    _, plan = _plan(world)
    assert plan["verdict"] == "blocked"
    assert len(plan["blockers"]) == 2
    tailnet = [b for b in plan["blockers"] if "tailnet_hosts" in b]
    general = [b for b in plan["blockers"] if b.startswith(BLOCKER_PREFIX)]
    assert len(tailnet) == 1 and "apply that with bay up first" not in tailnet[0]
    assert len(general) == 1 and "(backup other-db update)" in general[0]
    assert "tailnet" not in general[0]


def test_direct_remove_needs_no_backup_false_detour(
    world: dict[str, Path], box: FakeBox
) -> None:
    """The mount keeps its default backup; bay remove works at once."""
    edit_app(world, *WITH_BACKUP)
    do_up(world)
    _, plan = _plan(world)
    assert plan["blockers"] == [] and plan["verdict"] == "approve"


def test_a_second_bay_up_does_not_change_the_removal_plan(
    world: dict[str, Path], box: FakeBox
) -> None:
    """bay up first had nothing to do for these entries; the plan holds after it."""
    edit_app(world, *WITH_BACKUP)
    do_up(world)
    do_up(world)
    _, plan = _plan(world)
    assert plan["blockers"] == [] and plan["verdict"] == "approve"


def test_remove_applies_and_the_backup_step_does_not_break_the_run(
    world: dict[str, Path], box: FakeBox
) -> None:
    from test_plan_up import _approve_and_up

    edit_app(world, *WITH_BACKUP)
    edit_app(world, *JOB)
    do_up(world)
    _, plan = _plan(world)
    assert plan["blockers"] == []
    done = _approve_and_up(world, plan)
    assert done.exit_code == 0, done.output


# A backup or job step of ANOTHER project, or of none, still blocks. The compile diff cannot
# produce one with the fixture fleet, so the diff gets the step added.


def _step(kind: str, action: str, container: str, project: str | None) -> dict[str, Any]:
    return planmod._step(kind, action, "safe", f"{kind} of {container}", container=container,
                         project=project)


def _add_to_diff(monkeypatch: pytest.MonkeyPatch, extra: list[dict[str, Any]]) -> None:
    real = planmod.diff_steps

    def patched(*args: Any, **kw: Any) -> list[dict[str, Any]]:
        return [*real(*args, **kw), *[dict(s) for s in extra]]

    monkeypatch.setattr(planmod, "diff_steps", patched)


@pytest.mark.parametrize(
    "extra, shown",
    [
        ([("backup", "update", "other-db", "other")], "backup other-db update"),
        ([("job", "remove", "other-job", "other")], "job other-job remove"),
        ([("backup", "update", "orphan-db", None)], "backup orphan-db update"),
        ([("job", "remove", "orphan-job", None)], "job orphan-job remove"),
    ],
)
def test_backup_and_job_of_another_project_still_block(
    world: dict[str, Path],
    box: FakeBox,
    monkeypatch: pytest.MonkeyPatch,
    extra: list[tuple[str, str, str, str | None]],
    shown: str,
) -> None:
    do_up(world)
    _add_to_diff(monkeypatch, [_step(*e) for e in extra])
    result, plan = _plan(world)
    assert plan["verdict"] == "blocked" and result.exit_code == 20
    assert len(plan["blockers"]) == 1
    assert plan["blockers"][0] == (
        f"{BLOCKER_PREFIX} ({shown}); apply that with bay up first, then run bay remove again"
    )
    assert not [s for s in plan["steps"] if s["kind"] in ("backup", "job")]


def test_own_backup_plus_a_foreign_change_blocks_only_for_the_foreign_change(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    edit_app(world, *WITH_BACKUP)
    do_up(world)
    _add_to_diff(monkeypatch, [_step("job", "remove", "other-job", "other")])
    _, plan = _plan(world)
    assert plan["verdict"] == "blocked"
    assert len(plan["blockers"]) == 1
    assert "job other-job remove" in plan["blockers"][0]
    assert "backup webapp" not in plan["blockers"][0]
    # The own backup is still part of the removal plan.
    assert ("backup", "webapp", "update") in _kinds(plan)


def _own_tailnet_host(world: dict[str, Path]) -> None:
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
    do_up(world, reason="tailnet host", force=True)
