"""bay.toml `pitr` in the plan.

Switching WAL archiving on or off recreates the Postgres container (the
command and the mounts change): Postgres restarts once and every client loses
its connections, so the step needs an approval. A change of only the window or
the base backup hour is a backup step and recreates nothing.
"""
from __future__ import annotations

import pytest

from bay_cli import plan as planmod

# ── plan ────────────────────────────────────────────────────────────────────

_PITR = {"keep_days": 7, "base_hour": 1, "spool_volume": "shop-walspool",
         "container": "shop-postgres", "db_user": "postgres", "project": "shop"}


def _acc(pitr: dict | None) -> dict:
    acc = {"image": "postgres:17", "backup": {"method": "pg_dump", "format": "custom"}}
    if pitr is not None:
        acc["backup"]["pitr"] = dict(pitr)
        acc["command"] = ["postgres", "-c", "archive_mode=on"]
        acc["volumes"] = ["shop-walspool:/bay-wal"]
    return {"services": {"shop": {"image": "shop:1"}}, "accessories": {"shop-postgres": acc}}


def _steps(old: dict, new: dict) -> list[dict]:
    return planmod.diff_steps(
        old, new, project="shop", mine={"shop", "shop-postgres"}, resources=set(),
        running={"shop", "shop-postgres"},
    )


def _plan(steps: list[dict]) -> dict:
    plan = {"steps": steps, "blockers": []}
    planmod.decide(plan)
    return plan


def test_switching_pitr_on_restarts_postgres_and_needs_an_approval():
    steps = _steps(_acc(None), _acc(_PITR))
    pitr = [s for s in steps if "WAL archiving" in s["reason"]]
    # shared, not destructive: no data is at risk, and a dirty fleet does not hold it.
    assert [(s["kind"], s["action"], s["risk"], s["container"]) for s in pitr] == [
        ("container", "update", "shared", "shop-postgres")]
    assert pitr[0]["reason"].startswith("Postgres restarts once to switch WAL archiving on")
    assert pitr[0]["project"] == "shop"
    kinds = sorted((s["kind"], s["action"]) for s in steps)
    assert ("volume", "create") in kinds and ("backup", "update") in kinds
    assert _plan(steps)["verdict"] == "approve"


def test_switching_pitr_off_restarts_postgres_and_keeps_the_data():
    steps = _steps(_acc(_PITR), _acc(None))
    pitr = [s for s in steps if "WAL archiving" in s["reason"]]
    assert [s["risk"] for s in pitr] == ["shared"]
    assert pitr[0]["reason"].startswith("Postgres restarts once to switch WAL archiving off")
    assert "the spool volume shop-walspool (with any WAL not shipped yet) and the restic repo stay" in pitr[0]["reason"]
    assert _plan(steps)["verdict"] == "approve"
    # No destructive step: the spool holds no database data, and a destructive
    # step would hold the switch-off on a dirty fleet (found live on a test fleet).
    assert [s for s in steps if s["risk"] == "destructive"] == []
    spool = [s for s in steps if s["kind"] == "volume"]
    assert [(s["action"], s["risk"], s["resource"]) for s in spool] == [
        ("remove", "safe", "shop-walspool")]


def test_the_spool_never_pairs_with_another_volume_as_a_rename():
    old = _acc(None)
    old["accessories"]["shop-postgres"]["volumes"] = ["shop-old:/srv"]
    steps = _steps(old, _acc(_PITR))
    vols = sorted((s["action"], s["risk"], s["resource"]) for s in steps if s["kind"] == "volume")
    assert vols == [("create", "safe", "shop-walspool"), ("remove", "destructive", "shop-old")]


@pytest.mark.parametrize("key, value", [("keep_days", 14), ("base_hour", 5)])
def test_a_new_window_or_hour_recreates_nothing(key, value):
    steps = _steps(_acc(_PITR), _acc({**_PITR, key: value}))
    assert [(s["kind"], s["risk"]) for s in steps] == [("backup", "safe")]
    assert "pitr" in steps[0]["reason"]
    assert _plan(steps)["verdict"] == "auto"


def test_lowering_the_window_needs_an_approval_and_says_what_goes():
    steps = _steps(_acc(_PITR), _acc({**_PITR, "keep_days": 3}))
    assert [(s["kind"], s["risk"]) for s in steps] == [("backup", "shared")]
    reason = steps[0]["reason"]
    assert "pitr goes down from 7 to 3 days" in reason
    assert "deletes 4 day(s) of restore history" in reason
    assert "base backups older than 4 days, WAL older than 5 days" in reason
    assert _plan(steps)["verdict"] == "approve"


def test_raising_the_window_stays_safe():
    steps = _steps(_acc(_PITR), _acc({**_PITR, "keep_days": 30}))
    assert [(s["kind"], s["risk"]) for s in steps] == [("backup", "safe")]
    assert "goes down" not in steps[0]["reason"]


def test_a_new_container_with_pitr_restarts_nothing():
    old = {"services": {"shop": {"image": "shop:1"}}, "accessories": {}}
    steps = _steps(old, _acc(_PITR))
    assert not [s for s in steps if s["reason"].startswith("pitr")]



# ── backup_enabled: pitr needs the backup role on the box env ──────────────


class _Cx:
    def __init__(self, root):
        self.fleet_root = root


def _fleet(tmp_path, *, env_value=None, all_value=None):
    for group, value in (("production", env_value), ("all", all_value)):
        folder = tmp_path / "group_vars" / group
        folder.mkdir(parents=True, exist_ok=True)
        if value is not None:
            (folder / "main.yml").write_text(f"backup_enabled: {value}\n")
    return _Cx(tmp_path)


@pytest.mark.parametrize("env_value, all_value, blocked", [
    (None, None, True),            # unset: the role default is false
    ("false", "true", True),       # the box env wins over all
    (None, "true", False),
    ("true", None, False),
])
def test_pitr_without_backup_enabled_is_a_blocker(tmp_path, env_value, all_value, blocked):
    cx = _fleet(tmp_path, env_value=env_value, all_value=all_value)
    got = planmod.pitr_backup_disabled(cx, "production", _acc(_PITR), {"shop", "shop-postgres"})
    if blocked:
        assert got is not None and "shop-postgres set pitr" in got
        assert "backup_enabled is not true for production" in got
        plan = {"steps": [], "blockers": [got]}
        planmod.decide(plan)
        assert plan["verdict"] == "blocked"
    else:
        assert got is None


def test_the_blocker_reads_only_the_planned_containers_with_pitr(tmp_path):
    cx = _fleet(tmp_path)
    assert planmod.pitr_backup_disabled(cx, "production", _acc(None), {"shop-postgres"}) is None
    assert planmod.pitr_backup_disabled(cx, "production", _acc(_PITR), {"shop"}) is None
    assert planmod.pitr_backup_disabled(cx, None, _acc(_PITR), {"shop-postgres"}) is None


def test_the_plan_runs_the_backup_enabled_check():
    import inspect

    src = inspect.getsource(planmod)
    assert "pitr_off = pitr_backup_disabled(cx, box_env, out.wanted_data, names)" in src


def test_the_reasons_name_the_backup_role_and_what_stays():
    on = next(s for s in _steps(_acc(None), _acc(_PITR)) if "WAL archiving" in s["reason"])
    assert "the backup role (backup_enabled: true on the box env) ships the WAL" in on["reason"]
    off = next(s for s in _steps(_acc(_PITR), _acc(None)) if "WAL archiving" in s["reason"])
    assert "removes the shipping, base backup and maintenance timers" in off["reason"]
    assert "the restic repo stay" in off["reason"]


def test_validate_refuses_pitr_without_backup_enabled():
    from bay_cli.commands import validate as v

    result = v.ValidationResult()
    services = {"accessories": {"db": {"image": "postgres:17",
                                       "backup": {"method": "pg_dump", "pitr": _PITR}}}}
    v._validate_backup_config(services, {"group_vars/all/main.yml": {}}, result)
    assert any("db set pitr" in f and "backup_enabled" in f for f in result.failed)
    # A plain dump backup without backup_enabled stays a warning.
    result = v.ValidationResult()
    services["accessories"]["db"]["backup"] = {"method": "pg_dump"}
    v._validate_backup_config(services, {"group_vars/all/main.yml": {}}, result)
    assert result.failed == []
