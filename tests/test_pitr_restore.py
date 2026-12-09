"""bay backup pitr-restore: the filters, the CLI and the restore tasks."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT / "filter_plugins"))
sys.path.insert(0, str(Path(__file__).parent))

from bay_filters import bay_pitr_pick, bay_pitr_wal_check  # noqa: E402

from bay_cli.commands import backup  # noqa: E402
from bay_cli.errors import BayError  # noqa: E402

T0 = 1767225600  # 2026-01-01 00:00:00 UTC


def _iso(epoch: float) -> str:
    import datetime
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.123456789+00:00")


def _snap(sid: str, tags: list[str], start: float, end: float | None = None) -> dict:
    snap = {"id": sid, "short_id": sid[:8], "time": _iso(start), "tags": tags}
    if end is not None:
        snap["summary"] = {"backup_start": _iso(start), "backup_end": _iso(end)}
    return snap


# ── bay_pitr_pick ───────────────────────────────────────────────────────────


def _seg(n: int, tli: int = 1) -> str:
    return "%08X%08X%08X" % (tli, n >> 8, n & 0xFF)


def _wal(sid: str, start: float, cur: tuple[int, float] | None = None) -> dict:
    """A WAL snapshot; cur = (segment number, epoch) of the WAL position tag."""
    tags = ["wal", "shop-db"]
    if cur is not None:
        tags.append(f"cur:{_seg(cur[0])}@{int(cur[1])}")
    return _snap(sid, tags, start)


def test_pick_takes_the_newest_base_that_ended_before_the_target():
    snaps = [
        _snap("base1", ["base"], T0, T0 + 60),
        _snap("base2", ["base"], T0 + 86400, T0 + 86400 + 600),
        *[_wal(f"wal{i}", T0 + i * 3600, (i + 2, T0 + i * 3600)) for i in range(30)],
    ]
    # The second base ends 10 minutes after it starts: a target 5 minutes in
    # is before its consistent point, so the first base is the one.
    got = bay_pitr_pick(snaps, T0 + 86400 + 300)
    assert got["base"] == "base1" and got["error"] is None
    assert got["wal"] == [f"wal{i}" for i in range(30)]  # no upper time limit
    assert got["proof"] == "wal25" and got["stop"] == _seg(27)
    got = bay_pitr_pick(snaps, T0 + 86400 + 3600)
    assert got["base"] == "base2"
    assert got["wal"][0] == "wal24" and got["wal"][-1] == "wal29"
    # wal25 read its position at the target itself: not after it.
    assert got["proof"] == "wal26"


def test_the_proof_needs_a_position_read_10_seconds_after_the_target():
    snaps = [_snap("b", ["base"], T0, T0 + 10),
             _wal("w1", T0 + 100, (3, T0 + 100)),
             _wal("w2", T0 + 220, (4, T0 + 300)),   # read at the target: no proof
             _wal("w3", T0 + 340, (5, T0 + 309)),   # 9 s: inside the margin
             _wal("w4", T0 + 460, (6, T0 + 310))]
    got = bay_pitr_pick(snaps, T0 + 300)
    assert got["proof"] == "w4" and got["stop"] == _seg(6) and got["proof_at"] == T0 + 310


def test_an_idle_database_proves_a_time_with_a_proof_snapshot():
    snaps = [_snap("b", ["base"], T0, T0 + 10), _wal("w1", T0 + 100, (3, T0 + 100)),
             _snap("p1", ["walproof", "shop-db", f"cur:{_seg(4)}@{T0 + 3700}"], T0 + 3700)]
    got = bay_pitr_pick(snaps, T0 + 1800)
    assert got["proof"] == "p1" and got["stop"] == _seg(4)
    assert got["wal"] == ["w1"]  # a proof snapshot holds no WAL


def test_without_a_proof_the_error_names_the_latest_provable_time():
    snaps = [_snap("b", ["base"], T0, T0 + 10),
             _snap("p1", ["walproof", f"cur:{_seg(4)}@{T0 + 3600}"], T0 + 3600)]
    got = bay_pitr_pick(snaps, T0 + 7200)
    assert got["reason"] == "no_proof" and got["latest_proof_at"] == T0 + 3600
    assert "the latest time the archive can prove is 2026-01-01 00:59:50 UTC" in got["error"]


def test_the_base_tags_name_image_version_and_segment_size():
    snaps = [_snap("b", ["base", "pg:17", "image:postgres:17.2-alpine", "walseg:67108864"], T0, T0 + 10),
             _wal("w", T0 + 100, (3, T0 + 400))]
    got = bay_pitr_pick(snaps, T0 + 300)
    assert got["image"] == "postgres:17.2-alpine" and got["pg_major"] == 17
    assert got["seg_size"] == 67108864
    assert bay_pitr_pick([_snap("b", ["base"], T0, T0 + 10)], T0 + 300)["seg_size"] == 16777216


def test_a_late_proof_30_minutes_after_the_target_still_counts():
    snaps = [_snap("b", ["base"], T0, T0 + 10), _wal("w1", T0 + 100, (3, T0 + 100)),
             _wal("w2", T0 + 300 + 1800, (9, T0 + 300 + 1800))]
    got = bay_pitr_pick(snaps, T0 + 300)
    assert got["error"] is None and got["proof"] == "w2" and got["stop"] == _seg(9)
    assert got["wal"] == ["w1", "w2"]


def test_a_backlog_after_an_outage_ships_hours_later_and_is_read():
    # Shipping stopped at T0 + 200 and came back 5 hours later with the backlog.
    snaps = [_snap("b", ["base"], T0, T0 + 10), _wal("w1", T0 + 100, (3, T0 + 100)),
             _wal("late", T0 + 5 * 3600, (12, T0 + 5 * 3600))]
    got = bay_pitr_pick(snaps, T0 + 300)
    assert got["proof"] == "late" and got["wal"] == ["w1", "late"]


def test_no_proof_after_the_target_is_a_clear_error():
    snaps = [_snap("b", ["base"], T0, T0 + 10), _wal("w1", T0 + 100, (3, T0 + 100)),
             _wal("w2", T0 + 400)]  # no position tag: the query failed
    got = bay_pitr_pick(snaps, T0 + 300)
    assert got["reason"] == "no_proof" and got["stop"] is None
    assert "nothing proves that the archive holds the target" in got["error"]


def test_a_bad_position_tag_is_ignored():
    snaps = [_snap("b", ["base"], T0, T0 + 10),
             _snap("w1", ["wal", "cur:XYZ@1767226000", f"cur:{_seg(3)}@abc"], T0 + 400)]
    assert bay_pitr_pick(snaps, T0 + 300)["reason"] == "no_proof"


def test_pick_without_a_base_old_enough_says_so():
    snaps = [_snap("b", ["base"], T0 + 7200, T0 + 7300), _snap("w", ["wal"], T0 + 7400)]
    got = bay_pitr_pick(snaps, T0)
    assert got["base"] is None and got["reason"] == "no_base"
    assert got["error"].startswith("no base backup ended before the target time")
    assert "epoch" not in got["error"]
    assert got["oldest_base"] == T0 + 7200
    assert bay_pitr_pick([], T0)["oldest_base"] is None


def test_pick_falls_back_to_the_start_without_a_summary():
    got = bay_pitr_pick([_snap("b", ["base"], T0), _wal("w", T0 + 60, (2, T0 + 130))], T0 + 120)
    assert got["base"] == "b" and got["wal"] == ["w"] and got["stop"] == _seg(2)


# ── bay_pitr_wal_check ──────────────────────────────────────────────────────


def test_a_complete_chain_through_the_proof_file_is_ok():
    lines = [_seg(2), _seg(3), _seg(4), _seg(5), _seg(2) + ".00000028.backup", "00000001.history"]
    got = bay_pitr_wal_check(lines, _seg(2), _seg(4))
    assert got["ok"] and got["error"] is None and got["count"] == 3 and got["last"] == _seg(4)
    # Exactly the files up to S stay; S + 1 goes.
    assert got["drop"] == [_seg(5)]
    assert _seg(4) in got["keep"] and _seg(2) + ".00000028.backup" in got["keep"]


def test_a_hole_after_the_proof_file_does_not_matter():
    lines = [_seg(2), _seg(3), _seg(4), _seg(7), _seg(9)]
    got = bay_pitr_wal_check(lines, _seg(2), _seg(4))
    assert got["ok"] and got["drop"] == [_seg(7), _seg(9)]


def test_a_hole_before_the_proof_file_fails():
    got = bay_pitr_wal_check([_seg(2), _seg(4)], _seg(2), _seg(4))
    assert not got["ok"] and "WAL gap after " + _seg(2) in got["error"]


def test_the_proof_file_must_be_archived():
    got = bay_pitr_wal_check([_seg(2), _seg(3)], _seg(2), _seg(4))
    assert not got["ok"] and "is not archived yet" in got["error"]


def test_a_missing_first_file_fails():
    got = bay_pitr_wal_check([_seg(3), _seg(4)], _seg(2), _seg(4))
    assert not got["ok"] and "was not restored" in got["error"]
    assert not bay_pitr_wal_check([], "", _seg(2))["ok"]
    assert "no WAL file proves" in bay_pitr_wal_check([_seg(2)], _seg(2), None)["error"]


def test_the_chain_crosses_a_log_boundary():
    lines = ["0000000100000000000000FF", "000000010000000100000000", "000000010000000100000001"]
    got = bay_pitr_wal_check(lines, "0000000100000000000000FF", "000000010000000100000001")
    assert got["ok"] and got["count"] == 3


def test_a_chain_that_changes_timeline_fails_clearly():
    lines = [_seg(2), _seg(3), _seg(4, 2), _seg(5, 2), "00000002.history"]
    got = bay_pitr_wal_check(lines, _seg(2), _seg(5, 2))
    assert not got["ok"] and got["timeline"] == 1
    assert "changes timeline between the base (timeline 1) and the target (timeline 2" in got["error"]


def test_one_timeline_keeps_only_its_own_files():
    # The base is on timeline 2; old timeline 1 files and a later timeline 3 go.
    lines = [_seg(2, 2), _seg(3, 2), _seg(4, 2), _seg(3), "00000002.history", "00000003.history",
             _seg(4, 3)]
    got = bay_pitr_wal_check(lines, _seg(2, 2), _seg(4, 2))
    assert got["ok"] and got["count"] == 3 and got["timeline"] == 2
    assert got["drop"] == [_seg(3), "00000003.history", _seg(4, 3)]


def test_a_rollover_needs_the_last_segment_of_the_log():
    # 16 MiB: segments 00..FF per log. A gap right before the rollover fails.
    lines = ["0000000100000000000000FD", "0000000100000000000000FE", "000000010000000100000000"]
    got = bay_pitr_wal_check(lines, lines[0], lines[-1])
    assert not got["ok"]
    assert "WAL gap after 0000000100000000000000FE: 0000000100000000000000FF is missing" in got["error"]


def test_the_segment_size_sets_where_a_log_ends():
    # 64 MiB: 64 segments per log, so 3F is the last one.
    lines = ["00000001000000000000003F", "000000010000000100000000"]
    assert bay_pitr_wal_check(lines, lines[0], lines[1], 67108864)["ok"]
    assert not bay_pitr_wal_check(lines, lines[0], lines[1])["ok"]
    assert "power of two" in bay_pitr_wal_check(lines, lines[0], lines[1], 1000)["error"]


def test_the_proof_file_older_than_the_base_fails():
    got = bay_pitr_wal_check([_seg(2), _seg(3)], _seg(3), _seg(2))
    assert not got["ok"] and "older than the base" in got["error"]


def test_files_with_extra_columns_are_read_by_name():
    got = bay_pitr_wal_check([_seg(2) + " 1767225600.5", _seg(3) + " 1"], _seg(2), _seg(3))
    assert got["ok"] and got["count"] == 2


# ── the CLI ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("value, want, secs", [
    ("2026-01-31T14:05:00Z", "2026-01-31 14:05:00+00", 0),
    ("2026-01-31 14:05", "2026-01-31 14:05:00+00", 0),
    ("2026-01-31T15:05:30+01:00", "2026-01-31 14:05:30+00", 30),
    # The fraction stays: a cut to the second restored the commits of that
    # second away (found live: --to = now() of Postgres lost 100 rows).
    ("2026-01-31T14:05:30.5 UTC", "2026-01-31 14:05:30.5+00", 30),
    ("2026-01-31T14:05:00.858342Z", "2026-01-31 14:05:00.858342+00", 0),
    ("2026-01-31T14:05:00.1234567Z", "2026-01-31 14:05:00.123456+00", 0),
])
def test_the_target_time_is_utc(value, want, secs):
    got, epoch = backup._parse_pitr_time(value, now=T0 + 400 * 86400)
    assert got == want
    assert epoch == 1769868300 + secs


@pytest.mark.parametrize("value", ["yesterday", "2026-01-31", "2026-13-01 10:00"])
def test_a_bad_target_time_is_refused(value):
    with pytest.raises(BayError):
        backup._parse_pitr_time(value, now=T0 + 400 * 86400)


def test_a_future_target_time_is_refused():
    with pytest.raises(BayError, match="in the future"):
        backup._parse_pitr_time("2026-01-02 00:00", now=T0)


class _Cx:
    def __init__(self, path: Path):
        self.services_file = path


def _services(tmp_path: Path, accessories: dict) -> _Cx:
    path = tmp_path / "services.yml"
    path.write_text(yaml.safe_dump({"accessories": accessories}))
    return _Cx(path)


_PITR = {"keep_days": 7, "base_hour": 1, "spool_volume": "shop-walspool",
         "container": "shop-db", "db_user": "shop", "project": "shop"}


def test_the_project_names_its_pitr_database(tmp_path):
    cx = _services(tmp_path, {"shop-db": {"backup": {"method": "pg_dump", "pitr": _PITR}},
                              "blog-db": {"backup": {"method": "pg_dump"}}})
    assert backup._pitr_target(cx, "shop") == "shop-db"
    assert backup._pitr_target(cx, "shop-db") == "shop-db"
    with pytest.raises(BayError, match="has no database with pitr"):
        backup._pitr_target(cx, "blog")


def test_the_command_runs_the_playbook_on_the_one_host(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    cx = _services(tmp_path, {"shop-db": {"backup": {"method": "pg_dump", "pitr": _PITR}}})
    cx.framework_root = tmp_path
    cx.fleet_root = tmp_path
    monkeypatch.setattr(backup, "context_from", lambda ctx: cx)
    probes = []

    def fake_run_on_host(env, cmd, *, bay_dir, check=True, **kwargs):
        probes.append(cmd)
        return subprocess.CompletedProcess([], 0, f"box-1 | SUCCESS | rc=0 >>\n{backup._PRESENT_MARKER}\n", "")

    calls = []

    def fake_run_playbook(playbook, env, **kwargs):
        calls.append((playbook, env, kwargs))
        variables = json.loads(kwargs["extra_args"][1])
        Path(variables["pitr_restore_out"]).write_text(json.dumps({
            "to": variables["pitr_to"], "lsn": "0/3000060", "replay_time": "2026-01-31 14:04:58",
            "databases": [{"database": "shop", "tables": 3, "rows": 42}], "target_reached": True,
            "base": "abcdef123456", "wal_files": 4, "seconds": 12, "kept": False}))
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(backup, "_run_on_host", fake_run_on_host)
    monkeypatch.setattr(backup.ansible, "run_playbook", fake_run_playbook)
    result = CliRunner().invoke(backup.app, ["pitr-restore", "shop", "--to", "2026-01-31T14:05:00Z", "--json"])
    assert result.exit_code == 0, result.output
    assert probes == [f"if test -f /usr/local/lib/bay-pitr/ship-shop-db.sh; then echo {backup._PRESENT_MARKER}; fi"]
    (playbook, env, kwargs), = calls
    assert (playbook, env) == ("pitr-restore", "production")
    variables = json.loads(kwargs["extra_args"][1])
    assert kwargs["extra_args"][2:] == ["-l", "box-1"]
    assert variables["pitr_target"] == "shop-db"
    assert variables["pitr_to"] == "2026-01-31 14:05:00+00"
    assert variables["pitr_to_epoch"] == 1769868300
    assert variables["pitr_keep"] is False and variables["pitr_counts"] is False
    # stdout only: the fleet line goes to stderr.
    doc = json.loads(result.stdout)
    assert doc["ok"] and doc["host"] == "box-1" and doc["report"]["lsn"] == "0/3000060"


# ── the restore tasks ───────────────────────────────────────────────────────

_TASKS = yaml.safe_load((_REPO_ROOT / "roles" / "backup" / "tasks" / "restore_pitr.yml").read_text())


def _walk(tasks):
    for t in tasks:
        yield t
        for key in ("block", "rescue", "always"):
            yield from _walk(t.get(key) or [])


def test_the_playbook_is_linted_and_includes_the_tasks():
    play = yaml.safe_load((_REPO_ROOT / "pitr-restore.yml").read_text())
    assert play[0]["tasks"][0]["ansible.builtin.include_role"] == {
        "name": "backup", "tasks_from": "restore_pitr"}
    assert 'playbook: "pitr-restore.yml"' in (_REPO_ROOT / ".ansible-lint").read_text()


def test_every_docker_call_names_a_scratch_object():
    """No task may name the live container, its volumes or the spool."""
    text = (_REPO_ROOT / "roles" / "backup" / "tasks" / "restore_pitr.yml").read_text()
    for t in _walk(_TASKS):
        argv = (t.get("ansible.builtin.command") or {}).get("argv")
        if isinstance(argv, list) and argv and argv[0] == "docker":
            assert any("_pt_name" in str(a) for a in argv), t["name"]
    assert "docker exec {{ accessory" not in text and "pitr_target }} psql" not in text
    assert "_pt_spool" in text  # only in the safety assert
    assert text.count("_pt_spool") == 3


def test_the_scratch_postgres_recovers_with_the_restored_wal():
    block = next(t for t in _TASKS if "block" in t)
    rec = block["vars"]["_pt_recovery"]
    assert "restore_command=cp /restore-wal/%f %p" in rec
    assert "recovery_target_action=promote" in rec and "archive_mode=off" in rec
    run = block["vars"]["_pt_run"]
    assert run[run.index("--network") + 1] == "none"
    assert "-p" not in run and "--publish" not in run
    assert "{{ _pt_name }}-wal:/restore-wal:ro" in run
    assert run[-1] == "{{ _pt_run_image }}"
    assert run[run.index("--memory") + 1] == "{{ _pt_mem_mb }}m"
    assert "shared_buffers=256MB" in rec and "autovacuum=off" in rec
    start = next(t for t in block["block"] if t["name"].startswith("Start the scratch Postgres that"))
    assert "recovery_target_time=" in start["ansible.builtin.command"]["argv"]
    # Both passes stay on the timeline of the base, with no .history file.
    assert "'recovery_target_timeline=current'" in start["ansible.builtin.command"]["argv"]
    again = next(t for t in block["block"] if t["name"] == "Start the scratch Postgres again without a target time")
    assert "'recovery_target_timeline=current'" in again["ansible.builtin.shell"]["cmd"]
    text = (_REPO_ROOT / "roles" / "backup" / "tasks" / "restore_pitr.yml").read_text()
    assert "recovery_target_timeline=' ~" not in text


def test_cleanup_runs_unless_kept():
    block = next(t for t in _TASKS if "block" in t)
    names = [t["name"] for t in block["always"]]
    assert names == ["Remove the scratch container of the PITR restore",
                     "Remove the scratch volumes of the PITR restore",
                     "Remove the restic cache of the PITR restore"]
    for t in block["always"][:2]:
        assert t["when"] == "not (_pt_keep | bool)"
    assert block["always"][0]["ansible.builtin.command"]["argv"][:4] == ["docker", "rm", "-f", "-v"]
    # The cache goes always: it is the restore's own.
    assert "when" not in block["always"][2]


def test_the_first_tasks_name_safe_scratch_objects(tmp_path):
    from test_backup_volumes import _run

    first = [t for t in _TASKS if "block" not in t][:4]
    got = _run(tmp_path, first, {
        "accessories": {"shop-db": {"image": "postgres:17", "command": ["postgres"],
                                    "backup": {"method": "pg_dump", "pitr": _PITR}}},
        "pitr_target": "shop-db", "pitr_to": "2026-01-31 14:05:00+00", "pitr_to_epoch": 1769868300,
        "backup_pitr_env_dir": "/etc/bay/pitr", "backup_pitr_cache_dir": "/var/cache/bay-pitr",
        "stack_name": "bay",
    }, "{'name': _pt_name, 'spool': _pt_spool, 'user': _pt_user, 'keep': _pt_keep, 'cache': _pt_cache}")
    assert got["name"].startswith("bay-restore-test-pitr-shop-db-")
    assert got["cache"].startswith("/var/cache/bay-pitr/bay-restore-test-pitr-shop-db-")
    assert got["spool"] == "bay_shop-walspool" and got["user"] == "shop" and got["keep"] is False


def test_a_bad_target_time_stops_before_anything_starts(tmp_path):
    from test_backup_volumes import _run

    with pytest.raises(AssertionError, match="not a UTC time"):
        _run(tmp_path, _TASKS[:1], {
            "accessories": {"shop-db": {"backup": {"pitr": _PITR}}},
            "pitr_target": "shop-db", "pitr_to": "2026-01-31 14:05; rm -rf /", "pitr_to_epoch": 1,
        }, "1")


def _block_task(name: str) -> dict:
    return next(t for t in _walk(_TASKS) if t.get("name") == name)


def test_the_set_fact_tasks_read_restic_postgres_and_the_label(tmp_path):
    import base64

    from test_backup_volumes import _run

    snaps = [_snap("base1", ["base"], T0, T0 + 60),
             _snap("wal1", ["wal", "cur:000000010000000000000003@" + str(T0 + 400)], T0 + 120)]
    label = ("START WAL LOCATION: 0/2000028 (file 000000010000000000000002)\n"
             "CHECKPOINT LOCATION: 0/2000060\nLABEL: pg_basebackup base backup\n")
    tasks = [
        _block_task("Pick the base and the WAL of the target time"),
        _block_task("Remember the first WAL file of the base backup"),
        _block_task("Build the PITR restore report"),
    ]
    got = _run(tmp_path, tasks, {
        "_pt_snapshots": {"stdout_lines": ["some notice", json.dumps(snaps)]},
        "pitr_to_epoch": T0 + 300, "pitr_target": "shop-db", "pitr_to": "2026-01-01 00:05:00+00",
        "_pt_label": {"content": base64.b64encode(label.encode()).decode()},
        "_pt_result": {"rc": 0, "stdout_lines": ["S\tpostgres", "R\t0/3000060\t2026-01-01 00:04:58",
                                                 "D\tshop\t3\t42", "D\tblog\t1\t0",
                                                 "W\tcould not count the rows of database x", "junk"]},
        "_pt_check": {"count": 2, "last": "000000010000000000000003"},
        "_pt_wal_restore": {"stdout": "RESTORED 1"},
        "_pt_wait_first": {"rc": 3}, "_pt_keep": False, "_pt_name": "bay-restore-test-pitr-x-1",
        "_pt_started": 1, "_pt_counts": True, "_pt_run_image": "postgres:17", "_pt_image_warning": "",
    }, "{'pick': _pt_pick, 'start': _pt_start_file, 'report': _pt_report}")
    assert got["pick"]["base"] == "base1" and got["pick"]["wal"] == ["wal1"]
    assert got["pick"]["stop"] == "000000010000000000000003"
    assert got["start"] == "000000010000000000000002"
    report = got["report"]
    assert report["lsn"] == "0/3000060" and report["replay_time"] == "2026-01-01 00:04:58"
    assert report["databases"] == [{"database": "shop", "tables": 3, "rows": 42},
                                   {"database": "blog", "tables": 1, "rows": 0}]
    assert report["rows"] == 42 and report["tables"] == 4 and report["target_reached"] is False
    assert report["superuser"] == "postgres" and report["wal_snapshots"] == 1
    assert report["warnings"] == ["could not count the rows of database x"]
    assert report["proof"] == "wal1"


def _task_named(name: str) -> dict:
    found = [t for t in _walk_tasks(_TASKS) if t.get("name") == name]
    assert len(found) == 1, name
    return found[0]


def _walk_tasks(tasks: list) -> list:
    out = []
    for t in tasks or []:
        out.append(t)
        for key in ("block", "rescue", "always"):
            out.extend(_walk_tasks(t.get(key) or []))
    return out


@pytest.mark.parametrize(
    "name,var,values",
    [
        ("Stop when no base backup is old enough or nothing proves the target", "_pt_pick",
         [{"error": None}, {"error": "no base backup ended before the target time"}]),
        ("Stop when the restored WAL does not reach the target time", "_pt_check",
         [{"ok": True, "error": None}, {"ok": False, "error": "gap"}]),
    ],
)
def test_the_stop_conditions_are_booleans(name: str, var: str, values: list) -> None:
    # ansible-core 2.19+ refuses a conditional that is not a bool: `when: _pt_pick.error`
    # with error None failed every good restore on the box (found live on a test fleet).
    import jinja2

    when = _task_named(name)["when"]
    expr = jinja2.Environment().compile_expression(when)
    results = [expr(**{var: v}) for v in values]
    assert all(isinstance(r, bool) for r in results), results
    assert results == [False, True]


def test_the_task_takes_the_time_the_cli_makes():
    import re

    first = _TASKS[0]
    that = (first.get("assert") or first["ansible.builtin.assert"])["that"]
    pattern = next(t for t in that if t.startswith("pitr_to is match")).split("'")[1]
    for value in ("2026-01-31T14:05:00Z", "2026-01-31T14:05:00.858342Z", "2026-01-31 14:05:30.5"):
        got, _ = backup._parse_pitr_time(value, now=T0 + 400 * 86400)
        assert re.match(pattern, got), got
    assert not re.match(pattern, "2026-01-31 14:05:00.1; rm -rf /+00")


def test_a_time_before_the_window_names_the_end_of_the_oldest_base():
    snaps = [_snap("b1", ["base"], T0 + 3600, T0 + 3600 + 90), _snap("b2", ["base"], T0 + 90000, T0 + 90100)]
    got = bay_pitr_pick(snaps, T0 + 60)
    assert got["base"] is None
    assert got["error"] == ("no base backup ended before the target time "
                            "(the oldest base ended at 2026-01-01 01:01:30 UTC)")



def test_the_restore_keeps_exactly_the_files_up_to_the_proof(tmp_path):
    """List, check and remove run for real on a folder: S + 1 and later go."""
    from test_backup_volumes import _run

    wal = tmp_path / "walvol"
    wal.mkdir()
    names = ["000000010000000000000002", "000000010000000000000003", "000000010000000000000004",
             "000000010000000000000005", "000000010000000000000009", "00000001.history"]
    for n in names:
        (wal / n).write_text(n)
    tasks = [_block_task("List the restored WAL files"), _block_task("Check the restored WAL"),
             _block_task("Remove the restored WAL files after the proven segment")]
    got = _run(tmp_path, tasks, {"_pt_wal_mp": str(wal), "_pt_start_file": names[0],
                                 "_pt_pick": {"stop": names[2], "seg_size": 16777216}}, "_pt_check")
    assert got["ok"] and got["count"] == 3
    assert sorted(p.name for p in wal.iterdir()) == sorted(names[:3] + ["00000001.history"])


def test_the_wal_restore_stops_at_the_proof_file():
    task = _block_task("Restore the WAL snapshots into the WAL volume")
    cmd = task["ansible.builtin.shell"]["cmd"]
    assert "_pt_pick.stop | quote" in cmd and "break" in cmd
    assert task["register"] == "_pt_wal_restore"


def test_the_report_reads_as_the_bootstrap_superuser_and_never_fails_the_restore():
    block = next(t for t in _TASKS if "block" in t)
    sh = block["vars"]["_pt_report_sh"]
    assert "SELECT rolname FROM pg_roles WHERE oid = 10" in sh
    assert '-U "$su"' in sh and "set -e" not in sh
    task = _block_task("Read the result of the PITR restore")
    assert task["failed_when"] is False


def test_the_report_script_survives_a_failing_count(tmp_path):
    """Run the rendered report script with a fake docker: a failing count is a W line."""
    import jinja2
    import os
    import stat

    block = next(t for t in _TASKS if "block" in t)
    env = jinja2.Environment()
    env.filters["quote"] = lambda s: "'" + str(s).replace("'", "'\\''") + "'"
    env.filters["bool"] = bool
    script = env.from_string(block["vars"]["_pt_report_sh"]).render(
        _pt_name="scratch", _pt_user="pitr", _pt_counts=True)
    fake = tmp_path / "docker"
    fake.write_text(r"""#!/usr/bin/env bash
args="$*"
case "$args" in
  *"-U pitr"*"oid = 10"*) echo "pg_owner" ;;
  *"pg_last_wal_replay_lsn"*) printf 'R\t0/3000060\t2026-01-01 00:04:58.000001\n' ;;
  *"FROM pg_database"*) printf 'shop\nbroken\n' ;;
  *"-d shop"*) printf 'D\tshop\t3\t42\n' ;;
  *) exit 2 ;;
esac
""")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                          env=dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}"))
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == ["S\tpg_owner", "R\t0/3000060\t2026-01-01 00:04:58.000001",
                                        "D\tshop\t3\t42", "W\tcould not count the rows of database broken"]



def test_the_command_prints_the_warnings_of_the_report(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    cx = _services(tmp_path, {"shop-db": {"backup": {"method": "pg_dump", "pitr": _PITR}}})
    cx.framework_root = tmp_path
    cx.fleet_root = tmp_path
    monkeypatch.setattr(backup, "context_from", lambda ctx: cx)
    monkeypatch.setattr(backup, "_run_on_host", lambda *a, **k: subprocess.CompletedProcess(
        [], 0, f"box-1 | SUCCESS | rc=0 >>\n{backup._PRESENT_MARKER}\n", ""))

    def fake_run_playbook(playbook, env, **kwargs):
        variables = json.loads(kwargs["extra_args"][1])
        Path(variables["pitr_restore_out"]).write_text(json.dumps({
            "to": variables["pitr_to"], "lsn": "0/3000060", "databases": [], "target_reached": False,
            "last_wal": "000000010000000000000003", "warnings": ["could not count the rows of database x"],
            "base": "abcdef123456", "wal_files": 2, "seconds": 3, "kept": False}))
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(backup.ansible, "run_playbook", fake_run_playbook)
    result = CliRunner().invoke(backup.app, ["pitr-restore", "shop", "--to", "2026-01-31T14:05:00Z"])
    assert result.exit_code == 0, result.output
    assert "could not count the rows of database x (the restore itself worked)" in result.output



def test_the_scratch_image_comes_from_the_base(tmp_path):
    from test_backup_volumes import _run

    task = _block_task("Pick the image of the scratch Postgres")
    got = _run(tmp_path, [task], {"_pt_pick": {"image": "postgres:16.4"}, "_pt_image": "postgres:17"},
               "[_pt_run_image, _pt_image_warning]")
    assert got == ["postgres:16.4", ""]
    got = _run(tmp_path, [task], {"_pt_pick": {"image": None}, "_pt_image": "postgres:17"},
               "[_pt_run_image, _pt_image_warning]")
    assert got[0] == "postgres:17" and "no image tag" in got[1]


def _space_task():
    return _block_task("Stop when the box has not enough disk or memory for the PITR restore")


@pytest.mark.parametrize("disk, mem, ok", [
    (10 * 2**30, 4 * 2**30, True),
    # base 4 GiB * 1.25 + 10 WAL * 16 MiB + 2 GiB = 7.16 GiB
    (7 * 2**30, 4 * 2**30, False),
    (10 * 2**30, 512 * 2**20, False),
])
def test_the_restore_checks_disk_and_memory_first(tmp_path, disk, mem, ok):
    from test_backup_volumes import _run

    variables = {"_pt_free": {"stdout_lines": [str(disk), str(mem)]}, "_pt_mem_mb": 1024,
                 "_pt_size": {"stdout_lines": [json.dumps({"total_size": 4 * 2**30})]},
                 "_pt_pick": {"wal_until_proof": 10, "seg_size": 16777216}}
    if ok:
        assert _run(tmp_path, [_space_task()], variables, "'passed'") == "passed"
    else:
        with pytest.raises(AssertionError, match="Nothing was started"):
            _run(tmp_path, [_space_task()], variables, "'passed'")


def test_the_base_extracts_with_numeric_owners():
    task = _block_task("Restore the base backup into the data volume")
    assert "tar --numeric-owner -x" in task["ansible.builtin.shell"]["cmd"]


def test_the_counts_are_opt_in(tmp_path):
    import jinja2
    import os
    import stat

    block = next(t for t in _TASKS if "block" in t)
    env = jinja2.Environment(trim_blocks=True)
    env.filters["quote"] = lambda s: "'" + str(s) + "'"
    env.filters["bool"] = bool
    fake = tmp_path / "docker"
    fake.write_text("#!/usr/bin/env bash\ncase \"$*\" in *\"oid = 10\"*) echo pg_owner ;; "
                    "*pg_last_wal_replay_lsn*) printf 'R\\t0/1\\t\\n' ;; *) echo \"COUNTED $*\" ;; esac\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    for counts in (False, True):
        script = env.from_string(block["vars"]["_pt_report_sh"]).render(
            _pt_name="scratch", _pt_user="pitr", _pt_counts=counts)
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                              env=dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}"))
        assert proc.returncode == 0
        assert ("COUNTED" in proc.stdout) is counts


# ── review fixes: many WAL ids, disk bytes, the replay end, the cache ──────


def test_3000_wal_ids_go_through_a_file_not_the_command_line(tmp_path):
    """Seven days at one snapshot per 5 minutes are about 2,000 ids."""
    import os
    import stat

    from test_backup_volumes import _run

    # Real ids: 64 hex characters. 3,000 of them in one bash -c argument pass
    # the 128 KiB limit of one argument (MAX_ARG_STRLEN): "Argument list too long".
    ids = ["%064x" % i for i in range(3000)]
    task = _block_task("Restore the WAL snapshots into the WAL volume")
    assert "_pt_pick.wal" not in task["ansible.builtin.shell"]["cmd"]
    assert "wal-ids" in task["ansible.builtin.shell"]["cmd"]
    # restic restore <id> --target <stage>: one WAL file per snapshot,
    # segment 2 + the number of the id.
    fake = tmp_path / "restic"
    fake.write_text('#!/usr/bin/env bash\nid=$4; stage=$6; n=$((16#${id: -8} + 2))\n'
                    'mkdir -p "$stage/x"; printf -v f "%08X%08X%08X" 1 $((n / 256)) $((n % 256))\n'
                    ': > "$stage/x/$f"\n')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    env = tmp_path / "pitr.env"
    env.write_text("")
    wal = tmp_path / "walvol"
    wal.mkdir()
    tasks = [_block_task("Create the restic cache of the PITR restore"),
             _block_task("Write the WAL snapshot ids of the PITR restore"), task]
    last = 3001
    got = _run(tmp_path, tasks, {
        "_pt_cache": str(tmp_path / "cache"), "_pt_env": str(env), "_pt_wal_mp": str(wal),
        "backup_restic_bin": str(fake),
        "_pt_pick": {"wal": ids, "stop": "%08X%08X%08X" % (1, last // 256, last % 256)},
    }, "_pt_wal_restore.stdout")
    assert got.strip().endswith("RESTORED 3000")
    assert len(os.listdir(wal)) == 3000
    assert (tmp_path / "cache" / "wal-ids").read_text().split() == ids


def test_the_disk_check_sums_the_bytes_of_the_wal_snapshots():
    snaps = [_snap("base1", ["base"], T0, T0 + 60)]
    w1 = _wal("w1", T0 + 100)
    w1["summary"] = {"total_bytes_processed": 5 * 2**20, "data_added": 1}
    w2 = _wal("w2", T0 + 400, cur=(9, T0 + 400))
    w2["summary"] = {"data_added": 3 * 2**20}
    w3 = _wal("w3", T0 + 700)
    w3["summary"] = {"total_files_processed": 4}
    w4 = _wal("w4", T0 + 900)  # no summary: one segment
    w5 = _wal("w5", T0 + 400 + 3601)  # more than an hour after the proof
    w5["summary"] = {"total_bytes_processed": 2**40}
    got = bay_pitr_pick(snaps + [w1, w2, w3, w4, w5], T0 + 300)
    assert got["wal_until_proof"] == 4
    assert got["wal_bytes_until_proof"] == 5 * 2**20 + 3 * 2**20 + 4 * 16777216 + 16777216


def test_the_disk_need_uses_the_wal_bytes(tmp_path):
    from test_backup_volumes import _run

    variables = {"_pt_free": {"stdout_lines": [str(10 * 2**30), str(4 * 2**30)]}, "_pt_mem_mb": 1024,
                 "_pt_size": {"stdout_lines": [json.dumps({"total_size": 4 * 2**30})]},
                 "_pt_pick": {"wal_until_proof": 1, "seg_size": 16777216,
                              "wal_bytes_until_proof": 4 * 2**30}}
    # 4 GiB * 1.25 + 4 GiB of WAL + 2 GiB = 11 GiB > 10 GiB free
    with pytest.raises(AssertionError, match="Nothing was started"):
        _run(tmp_path, [_space_task()], variables, "'passed'")


def test_a_refusal_before_the_restore_still_removes_the_cache():
    block = next(t for t in _TASKS if "block" in t)
    inner = [t["name"] for t in block["block"]]
    for name in ("Create the restic cache of the PITR restore", "List the snapshots of the PITR repo",
                 "Stop when no base backup is old enough or nothing proves the target",
                 "Stop when the box has not enough disk or memory for the PITR restore"):
        assert name in inner, name
    assert inner.index("Stop when the box has not enough disk or memory for the PITR restore") < inner.index(
        "Create the scratch volumes of the PITR restore")
    outside = [t for t in _TASKS if "block" not in t]
    for t in outside:
        assert "_pt_cache" not in json.dumps(t.get("environment") or {}), t["name"]
        assert "restic" not in json.dumps(t), t["name"]


@pytest.mark.parametrize("lsn, whole, ok, seg", [
    # pass 1: anywhere from the first file of the base through S
    ("0/302F120", False, True, "000000010000000000000003"),
    ("0/2000100", False, True, "000000010000000000000002"),
    ("0/6000100", False, False, "000000010000000000000006"),
    # pass 2: in S itself; an end at the boundary after a switch counts for S
    ("0/5000000", True, True, "000000010000000000000004"),
    ("0/4000060", True, True, "000000010000000000000004"),
    ("0/3FFFFFF", True, False, "000000010000000000000003"),
    ("", True, False, None),
    ("garbage", False, False, None),
])
def test_the_replay_must_end_in_the_proven_wal(lsn, whole, ok, seg):
    from bay_filters import bay_pitr_reached

    got = bay_pitr_reached(lsn, "000000010000000000000002", "000000010000000000000004", 16777216, whole)
    assert got["ok"] is ok and got["segment"] == seg
    assert (got["error"] is None) is ok


def test_the_replay_end_crosses_a_log_boundary():
    from bay_filters import bay_pitr_reached

    got = bay_pitr_reached("1/0", "0000000200000000000000F0", "0000000200000000000000FF", 16777216, True)
    assert got == {"ok": True, "error": None, "segment": "0000000200000000000000FF"}
    got = bay_pitr_reached("1/40", "0000000200000000000000F0", "000000020000000100000000", 16777216, True)
    assert got["ok"] and got["segment"] == "000000020000000100000000"


def test_the_restore_fails_when_the_replay_ends_elsewhere(tmp_path):
    from test_backup_volumes import _run

    tasks = [_block_task("Check where the replay of the scratch Postgres ended"),
             _block_task("Stop when the replay did not end in the proven WAL"),
             _block_task("Record where the replay ended")]
    base = {"_pt_start_file": "000000010000000000000002", "pitr_target": "shop-db",
            "pitr_to": "2026-01-01 00:05:00+00",
            "_pt_pick": {"stop": "000000010000000000000004", "seg_size": 16777216}}
    # set_fact cannot override an extra var (-e): the report comes as a play var.
    got = _run(tmp_path, tasks, {**base, "_pt_wait_first": {"rc": 3}}, "_pt_report",
               play_vars={"_pt_report": {"lsn": "0/5000000"}})
    assert got["reached_wal"] == "000000010000000000000004"
    with pytest.raises(AssertionError, match="not in the proven WAL file 000000010000000000000004"):
        _run(tmp_path, tasks, {**base, "_pt_wait_first": {"rc": 3}}, "_pt_report",
             play_vars={"_pt_report": {"lsn": "0/3000100"}})
    names = [t["name"] for t in next(t for t in _TASKS if "block" in t)["block"]]
    assert names.index("Build the PITR restore report") < names.index(
        "Check where the replay of the scratch Postgres ended") < names.index(
        "Hand the PITR restore report to the CLI")


@pytest.mark.parametrize("version, warn", [
    ("postgres (PostgreSQL) 16.4 (Debian 16.4-1.pgdg120+1)", True),
    ("postgres (PostgreSQL) 17.2 (Debian 17.2-1.pgdg120+1)", False),
    ("", False),
])
def test_the_restore_warns_when_the_image_runs_another_major_version(tmp_path, version, warn):
    from test_backup_volumes import _run

    read = _block_task("Read the Postgres version of the scratch image")
    argv = read["ansible.builtin.command"]["argv"]
    assert argv[:3] == ["docker", "run", "--rm"] and "{{ _pt_name }}-version" in argv
    assert argv[argv.index("--network") + 1] == "none"
    task = _block_task("Note a major version of the image that differs from the base")
    got = _run(tmp_path, [task], {"_pt_run_image": "postgres:16", "_pt_pick": {"pg_major": 17},
                                  "_pt_image_version": {"stdout": version}}, "_pt_image_warning",
               play_vars={"_pt_image_warning": ""})
    if warn:
        assert "the base was taken with Postgres 17, but the image postgres:16 runs Postgres 16" in got
    else:
        assert got.strip() == ""


@pytest.mark.parametrize("counts", [False, True])
def test_the_report_has_rows_and_tables_only_with_counts(tmp_path, counts):
    from test_backup_volumes import _run

    lines = ["S\tpg_owner", "R\t0/302F120\t2026-01-01 00:04:00.000000"]
    if counts:
        lines.append("D\tshop\t3\t120")
    got = _run(tmp_path, [_block_task("Build the PITR restore report")], {
        "_pt_result": {"rc": 0, "stdout_lines": lines}, "_pt_counts": counts, "_pt_keep": False,
        "_pt_pick": {"base": "b", "base_start": 1, "base_end": 2, "proof": "p", "proof_at": 3},
        "_pt_check": {"count": 2, "last": "000000010000000000000003"}, "_pt_wait_first": {"rc": 0},
        "_pt_wal_restore": {"stdout": "RESTORED 2"}, "_pt_name": "scratch", "_pt_run_image": "postgres:17",
        "_pt_image_warning": "", "_pt_started": 1, "pitr_target": "shop-db", "pitr_to": "x",
    }, "_pt_report")
    assert got["counts"] is counts and got["lsn"] == "0/302F120"
    if counts:
        assert got["rows"] == 120 and got["tables"] == 3
    else:
        assert "rows" not in got and "tables" not in got
