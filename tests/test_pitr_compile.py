"""bay.toml `pitr`: continuous WAL archiving of a project database.

Validator, compiler and plan. `[services.<x>.backup] pitr = "<N>d"` mounts a
spool volume at /bay-wal, appends the archive settings to the Postgres command
(as a LIST, so archive_command stays one argv element) and writes
`backup.pitr` for the backup role. Switching it on or off restarts Postgres,
so the plan asks for an approval; a change of only the window or the hour is a
backup step and recreates nothing.
"""
from __future__ import annotations

import shlex
import shutil
from pathlib import Path

import pytest
import yaml

from bay_cli import bay_toml, compiler
from bay_cli.fleet import load_inputs

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "tests" / "fixtures" / "fleet_min"
SHOP = Path("checkouts") / "shop" / "bay.toml"

ARCHIVE = ("archive_command=cp %p /bay-wal/.%f.tmp && sync /bay-wal/.%f.tmp"
           " && mv -f /bay-wal/.%f.tmp /bay-wal/%f && sync /bay-wal")


@pytest.fixture
def fleet(tmp_path: Path) -> Path:
    dest = tmp_path / "fleet"
    shutil.copytree(FIXTURE, dest)
    return dest


def _add_db(root: Path, *, command: str | None, backup: str) -> None:
    path = root / SHOP
    text = path.read_text()
    cmd = f"command = {command!r}\n".replace("'", '"') if command is not None else ""
    block = (
        '[services.db]\ninherit = false\nimage = "postgres:17"\nmemory = "1g"\n' + cmd
        + '\n[services.db.env]\nPOSTGRES_USER = "shop"\n'
        + f"\n[services.db.backup]\n{backup}\n"
    )
    path.write_text(text.replace("[services.warmer]\n", block + "\n[services.warmer]\n", 1))


def compiled(root: Path) -> dict:
    result = compiler.compile_fleet(
        load_inputs(root, checkouts={"shop": root / "checkouts" / "shop"})
    )
    return yaml.safe_load(result.body())


# ── compile ─────────────────────────────────────────────────────────────────


def test_pitr_compiles_the_spool_the_command_and_the_backup_block(fleet):
    _add_db(fleet, command="postgres -c shared_buffers=256MB",
            backup='method = "pg_dump"\npitr = "7d"\npitr_base_hour = 4')
    out = compiled(fleet)
    db = out["accessories"]["shop-db"]
    assert db["volumes"] == ["shop-walspool:/bay-wal"]
    assert db["command"] == [
        "postgres", "-c", "shared_buffers=256MB",
        "-c", "archive_mode=on", "-c", "archive_timeout=300", "-c", ARCHIVE,
    ]
    assert db["backup"]["pitr"] == {
        "keep_days": 7, "base_hour": 4, "spool_volume": "shop-walspool",
        "container": "shop-db", "db_user": "shop", "project": "shop",
    }
    # The spool is never a volume backup (the shipper empties it), and the
    # postgres user of the official image owns it.
    assert "shop-walspool" not in (out.get("volume_backups") or {})
    assert out["volume_owners"]["shop-walspool"] == {"container": "shop-db", "owner": "999:999"}
    # The other environment gets its own spool.
    assert out["accessories"]["shop-staging-db"]["volumes"] == ["shop-staging-walspool:/bay-wal"]


def test_a_service_without_command_gets_postgres_plus_the_options(fleet):
    """docker-entrypoint.sh initialises and drops to the postgres user only for
    a command that starts with `postgres` (it prepends it to a leading `-`
    option): the compiled list starts with it."""
    _add_db(fleet, command=None, backup='method = "pg_dump"\npitr = "3d"\npitr_owner = "70:70"')
    db = compiled(fleet)["accessories"]["shop-db"]
    assert db["command"] == [
        "postgres", "-c", "archive_mode=on", "-c", "archive_timeout=300", "-c", ARCHIVE,
    ]
    assert db["backup"]["pitr"]["base_hour"] == 1
    assert compiled(fleet)["volume_owners"]["shop-walspool"]["owner"] == "70:70"


def test_pitr_user_wins_over_postgres_user(fleet):
    _add_db(fleet, command=None, backup='method = "pg_dump"\npitr = "7d"\npitr_user = "backup"')
    assert compiled(fleet)["accessories"]["shop-db"]["backup"]["pitr"]["db_user"] == "backup"


def test_the_archive_command_syncs_before_it_reports_success():
    """Postgres may recycle a WAL file once archive_command exits 0: the copy
    and the rename must be on disk first."""
    parts = ARCHIVE.removeprefix("archive_command=").split(" && ")
    assert parts == ["cp %p /bay-wal/.%f.tmp", "sync /bay-wal/.%f.tmp",
                     "mv -f /bay-wal/.%f.tmp /bay-wal/%f", "sync /bay-wal"]
    assert bay_toml.PITR_SERVER_ARGS[-1] == ARCHIVE


def test_a_command_of_options_only_keeps_its_form(fleet):
    _add_db(fleet, command="-c max_connections=200",
            backup='method = "pg_dump"\npitr = "7d"')
    db = compiled(fleet)["accessories"]["shop-db"]
    assert db["command"][:2] == ["-c", "max_connections=200"]
    assert db["command"][-1] == ARCHIVE


def test_archive_command_reaches_postgres_as_one_argument(fleet):
    """The reconciler hands the compiled command to docker-py; a list goes to
    the Docker API as it is (only a string is shlex-split), and
    docker-entrypoint.sh ends with exec "$@": no shell splits it on the way."""
    _add_db(fleet, command="postgres", backup='method = "pg_dump"\npitr = "7d"')
    cmd = compiled(fleet)["accessories"]["shop-db"]["command"]
    assert isinstance(cmd, list)
    assert cmd.count(ARCHIVE) == 1
    # The backup role's scratch restore reads the command the same way.
    import importlib.util
    spec = importlib.util.spec_from_file_location("bf", ROOT / "filter_plugins" / "bay_filters.py")
    bf = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bf)
    assert bf.bay_shlex_split(cmd) == cmd
    # A string would have been split apart: the reason the command is a list.
    assert len(shlex.split(" ".join(cmd))) > len(cmd)


def test_no_pitr_changes_nothing(fleet):
    _add_db(fleet, command="postgres", backup='method = "pg_dump"')
    db = compiled(fleet)["accessories"]["shop-db"]
    assert db["command"] == "postgres"
    assert "volumes" not in db
    assert "pitr" not in db["backup"]


# ── validator ───────────────────────────────────────────────────────────────


def _doc(service: dict, **top) -> dict:
    return {"name": "shop", "fleet": "f", "image": "x:1", "services": {"db": service},
            "port": 3000, "access": {"mode": "public"}, "deploy": {"production": {"box": "b"}}, **top}


def _msgs(doc: dict) -> list[str]:
    return [f"{v.path}: {v.message}" for v in bay_toml.validate(doc)]


def test_validator_accepts_pitr():
    doc = _doc({"image": "postgres:17", "command": "postgres -c shared_buffers=1GB",
                "backup": {"method": "pg_dump", "pitr": "35d", "pitr_base_hour": 23,
                           "pitr_owner": "999:999", "pitr_user": "bay_backup"}})
    assert _msgs(doc) == []


@pytest.mark.parametrize("value", ["", "1backup", "back-up", "Back up", 'a"b', "x" * 64, 5])
def test_validator_refuses_a_pitr_user_that_is_not_a_plain_role_name(value):
    doc = _doc({"image": "postgres:17", "backup": {"method": "pg_dump", "pitr": "7d",
                                                   "pitr_user": value}})
    assert any("backup.pitr_user" in m for m in _msgs(doc)), _msgs(doc)


@pytest.mark.parametrize("value", ["0d", "36d", "7", "1w", "12h", "07d"])
def test_validator_refuses_a_bad_window(value):
    doc = _doc({"image": "postgres:17", "backup": {"method": "pg_dump", "pitr": value}})
    assert any("backup.pitr" in m and "1d to 35d" in m for m in _msgs(doc)), _msgs(doc)


@pytest.mark.parametrize("key, value", [("pitr_base_hour", 3), ("pitr_owner", "999:999"),
                                        ("pitr_user", "backup")])
def test_validator_refuses_pitr_keys_without_pitr(key, value):
    doc = _doc({"image": "postgres:17", "backup": {"method": "pg_dump", key: value}})
    assert any(f"backup.{key}" in m and "only with pitr" in m for m in _msgs(doc)), _msgs(doc)


def test_validator_refuses_pitr_without_pg_dump():
    doc = _doc({"image": "postgres:17", "backup": {"method": "mysql", "pitr": "7d"}})
    assert any("backup" in m and "pg_dump" in m for m in _msgs(doc)), _msgs(doc)


@pytest.mark.parametrize("command, word", [
    ("postgres -c archive_mode=on", "archive_mode"),
    ("postgres -c 'archive_command=/bin/true'", "archive_command"),
    ("postgres --archive-timeout=60", "archive_timeout"),
    ("postgres -carchive_library=basic_archive", "archive_library"),
    ("postgres -c wal_level=minimal", "wal_level=minimal"),
    ("docker-entrypoint.sh postgres", "must start with postgres"),
    ("bash -c 'postgres'", "must start with postgres"),
])
def test_validator_refuses_a_command_that_fights_pitr(command, word):
    doc = _doc({"image": "postgres:17", "command": command,
                "backup": {"method": "pg_dump", "pitr": "7d"}})
    assert any("services.db.command" in m and word in m for m in _msgs(doc)), _msgs(doc)


def test_a_command_that_fights_pitr_is_fine_without_pitr():
    doc = _doc({"image": "postgres:17", "command": "postgres -c wal_level=minimal",
                "backup": {"method": "pg_dump"}})
    assert _msgs(doc) == []


def test_validator_refuses_a_second_pitr_service():
    doc = _doc({"image": "postgres:17", "backup": {"method": "pg_dump", "pitr": "7d"}})
    doc["services"]["db2"] = {"image": "postgres:17", "backup": {"method": "pg_dump", "pitr": "7d"}}
    assert any("services.db2.backup.pitr" in m and "one service per project" in m
               for m in _msgs(doc)), _msgs(doc)


def test_validator_refuses_the_spool_name_and_path():
    doc = _doc({"image": "postgres:17", "backup": {"method": "pg_dump", "pitr": "7d"},
                "mounts": [{"volume": "walspool", "path": "/x"},
                           {"volume": "other", "path": "/bay-wal/"}]})
    msgs = _msgs(doc)
    assert any("mounts[0].volume" in m and "WAL spool" in m for m in msgs), msgs
    assert any("mounts[1].path" in m and "/bay-wal" in m for m in msgs), msgs
