"""bay.toml pitr on the box: WAL shipping, the daily base backup, the units.

pitr-ship.sh and pitr-base.sh are rendered from the real templates and run with
bash in a temp dir. The shared alert snippet is swapped for a stub that logs
each bay_notify call; docker and restic are fakes on PATH. The spool volume is
a plain temp directory (the fake `docker volume inspect` prints it).
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parent.parent
_TEMPLATES = _REPO_ROOT / "roles" / "backup" / "templates"
_TASKS = _REPO_ROOT / "roles" / "backup" / "tasks"

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from helpers import make_ansible_env  # noqa: E402

_STUB_NOTIFY = r"""BAY_HOST="testhost"
bay_html_escape() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }
bay_notify() { printf '%s\t%s\n' "$1" "$(printf '%s' "$2" | tr '\n' '|')" >> "${NOTIFY_LOG}"; }
"""

# docker volume inspect prints FAKE_MP (or fails with FAKE_NO_VOLUME);
# docker exec ... psql prints FAKE_ARCH (pg_stat_archiver), or fails without it;
# the WAL position query prints FAKE_POS (two lines), or fails without it.
_FAKE_DOCKER = r"""#!/usr/bin/env bash
echo "docker $*" >> "${CALLS}"
case "$1 $2" in
  "volume inspect") [ -n "${FAKE_NO_VOLUME:-}" ] && exit 1; echo "${FAKE_MP}"; exit 0 ;;
esac
if [ "$1" = inspect ]; then
  [ -n "${FAKE_IMAGE:-}" ] || exit 1; echo "${FAKE_IMAGE}"; exit 0
fi
if [ "$1" = exec ] && [[ " $* " == *server_version_num* ]]; then
  [ -n "${FAKE_META:-}" ] || exit 2; printf '%s\n' "${FAKE_META}"; exit 0
fi
if [ "$1" = exec ] && [[ " $* " == *pg_switch_wal* ]]; then
  [ -n "${FAKE_SWITCH_FAIL:-}" ] && { echo "ERROR:  permission denied for function pg_switch_wal" >&2; exit 1; }
  echo 0/7000100; exit 0
fi
if [ "$1" = exec ] && [[ " $* " == *pg_walfile_name* ]]; then
  [ -n "${FAKE_POS:-}" ] || exit 2; printf '%s\n' "${FAKE_POS}"; exit 0
fi
case "$1" in
  exec) [ -n "${FAKE_ARCH:-}" ] || exit 2; echo "${FAKE_ARCH}"; exit 0 ;;
esac
exit 97
"""

# df -P <path>: a disk with FAKE_FREE_PCT percent free (default 50).
_FAKE_DF = r"""#!/usr/bin/env bash
echo "Filesystem 1024-blocks Used Available Capacity Mounted on"
echo "/dev/fake 1000 $((1000 - ${FAKE_FREE_PCT:-50} * 10)) $((${FAKE_FREE_PCT:-50} * 10)) 50% /"
"""

# restic backup --files-from-verbatim <list>: keeps a copy of the list and
# checks that every listed file is there. FAKE_RESTIC_RC sets the exit code.
# For the base backup (--stdin-from-command) it prints the saved line, and
# fails like restic when FAKE_DUMP_FAIL is set. stats --json prints a size.
_FAKE_RESTIC = r"""#!/usr/bin/env bash
echo "restic $*" >> "${CALLS}"
case "$1" in
  backup)
    if [[ " $* " == *" --files-from-verbatim "* ]]; then
      list=""
      prev=""
      for a in "$@"; do [ "$prev" = --files-from-verbatim ] && list="$a"; prev="$a"; done
      while IFS= read -r f; do [ -f "$f" ] || { echo "missing $f" >&2; exit 9; }; done < "$list"
      if [ -n "${FAKE_RESTIC_RCS:-}" ]; then
        # One exit code per backup call, in order; the last one repeats.
        n=$(cat "${CALLS}.n" 2>/dev/null || echo 0); echo $((n + 1)) > "${CALLS}.n"
        set -- $FAKE_RESTIC_RCS; shift "$(( n < $# ? n : $# - 1 ))"; rc=$1
      else
        rc=${FAKE_RESTIC_RC:-0}
      fi
      [ "$rc" -eq 0 ] && cp "$list" "${SHIPPED_LIST}.$(date +%s%N)"
      exit "$rc"
    fi
    if [ -n "${FAKE_DUMP_FAIL:-}" ]; then
      echo "Fatal: command failed: exit status ${FAKE_DUMP_FAIL}" >&2
      exit 1
    fi
    echo "snapshot 1a2b3c4d saved"
    exit 0 ;;
  stats) echo '{"total_size": '"${FAKE_SIZE:-5000}"'}'; exit 0 ;;
  forget|unlock) exit 0 ;;
esac
exit 0
"""


def _render(name: str, root: Path, **ctx) -> str:
    tdir = root / "templates"
    tdir.mkdir(exist_ok=True)
    shutil.copy(_TEMPLATES / name, tdir / name)
    shutil.copy(_TEMPLATES / "_restic_backup.sh.j2", tdir / "_restic_backup.sh.j2")
    (tdir / "_notify.sh.j2").write_text(_STUB_NOTIFY)
    return make_ansible_env(tdir).get_template(name).render(**ctx)


def _ctx(root: Path, **t) -> dict:
    target = {"name": "shop-db", "container": "shop-db", "db_user": "shop", "keep_days": 7,
              "base_hour": 1, "volume": "bay_shop-walspool",
              "repo": "s3:s3.example.com/bucket/backups/host1/shop-db-pitr", **t}
    return dict(
        ansible_managed="test", t=target, inventory_hostname="host1",
        backup_restic_bin="restic", backup_status_dir=str(root / "status"),
        backup_lock_dir=str(root / "locks"), backup_pitr_env_dir=str(root / "env"),
        backup_pitr_run_dir=str(root / "run"), backup_pitr_cache_dir=str(root / "cache"),
        backup_pitr_restic_host="bay-pitr", backup_pitr_ship_retry_lock="5m",
        backup_pitr_stale_seconds=900, backup_pitr_alert_repeat_minutes=60,
        backup_pitr_base_timeout_seconds=21600, backup_pitr_base_margin_seconds=1800,
        backup_pitr_ship_batch=64, backup_pitr_ship_budget_seconds=1200,
        backup_pitr_proof_seconds=3600, backup_pitr_free_min_pct=10,
        backup_pitr_base_max_rate="50M",
        backup_restic_password="pw", backup_pitr_s3_access_key_id="id",
        backup_pitr_s3_secret_access_key="key",
    )


class Box:
    def __init__(self, root: Path, script: str):
        if not shutil.which("jq") or not shutil.which("flock"):
            pytest.skip("jq or flock is not installed")
        self.root = root
        self.spool = root / "spool"
        self.status = root / "status"
        for d in (self.spool, self.status, root / "bin", root / "env", root / "locks"):
            d.mkdir(parents=True, exist_ok=True)
        (root / "env" / "shop-db.env").write_text("export RESTIC_PASSWORD=pw\n")
        for name, body in (("docker", _FAKE_DOCKER), ("restic", _FAKE_RESTIC), ("df", _FAKE_DF)):
            (root / "bin" / name).write_text(body)
            (root / "bin" / name).chmod(0o755)
        self.calls = root / "calls.log"
        self.log = root / "notify.log"
        self.script = root / script.removesuffix(".j2")
        self.script.write_text(_render(script, root, **_ctx(root)))

    def wal(self, *names: str, age_s: float = 0) -> None:
        for n in names:
            p = self.spool / n
            p.write_text(n)
            t = time.time() - age_s
            os.utime(p, (t, t))

    def run(self, **env) -> subprocess.CompletedProcess:
        # Postgres answers the position query unless a test says otherwise.
        env.setdefault("FAKE_POS", f"{int(time.time())}\n000000010000000000000003")
        full = dict(os.environ, NOTIFY_LOG=str(self.log), CALLS=str(self.calls),
                    FAKE_MP=str(self.spool), SHIPPED_LIST=str(self.root / "shipped"),
                    PATH=f"{self.root / 'bin'}:{os.environ['PATH']}", **env)
        return subprocess.run(["bash", str(self.script)], capture_output=True, text=True, env=full)

    def state(self) -> dict:
        return json.loads((self.status / "shop-db.pitr.json").read_text())

    def shipped(self) -> list[list[str]]:
        return [p.read_text().splitlines() for p in sorted(self.root.glob("shipped.*"))]

    def alerts(self) -> list[str]:
        return [l.split("\t", 1)[0] for l in self.log.read_text().splitlines()] if self.log.exists() else []

    def restic_calls(self) -> list[str]:
        return [l for l in self.calls.read_text().splitlines() if l.startswith("restic ")] \
            if self.calls.exists() else []


SEG1, SEG2 = "000000010000000000000001", "000000010000000000000002"
BACKUP = "000000010000000000000002.00000028.backup"
HISTORY = "00000002.history"


@pytest.fixture
def ship(tmp_path) -> Box:
    return Box(tmp_path, "pitr-ship.sh.j2")


def test_the_rendered_scripts_parse(tmp_path):
    for name in ("pitr-ship.sh.j2", "pitr-base.sh.j2", "pitr-maintenance.sh.j2"):
        path = tmp_path / name.removesuffix(".j2")
        path.write_text(_render(name, tmp_path, **_ctx(tmp_path)))
        assert subprocess.run(["bash", "-n", str(path)]).returncode == 0, name


def test_a_good_run_ships_and_deletes_exactly_the_listed_files(ship):
    ship.wal(SEG1, SEG2, BACKUP, HISTORY)
    # Half-written (archive_command still copying) and foreign files stay.
    ship.wal(f".{SEG2}.tmp", "notes.txt", "00000001000000000000000G")
    proc = ship.run(FAKE_ARCH="0 0 7")
    assert proc.returncode == 0, proc.stderr
    assert ship.shipped() == [[str(ship.spool / n) for n in sorted([SEG1, SEG2, BACKUP, HISTORY])]]
    assert sorted(p.name for p in ship.spool.iterdir()) == sorted(
        [f".{SEG2}.tmp", "notes.txt", "00000001000000000000000G"])
    backup = next(c for c in ship.restic_calls() if c.startswith("restic backup"))
    assert "--tag wal" in backup and "--tag shop-db" in backup and "--host bay-pitr" in backup
    state = ship.state()
    assert state["shipped"] == 4 and state["spool_count"] == 0 and state["error"] is None
    assert state["last_success"] == state["at"]
    assert state["archiver"] == {"failed_count": 0, "last_failed_time": 0, "archived_count": 7}
    assert ship.alerts() == []


@pytest.mark.parametrize("rc", [1, 3, 10])
def test_a_failed_run_deletes_nothing(ship, rc):
    """Exit 3 stored a snapshot without every file: still delete nothing."""
    ship.wal(SEG1, SEG2)
    proc = ship.run(FAKE_RESTIC_RC=str(rc), FAKE_ARCH="0 0 7")
    assert proc.returncode == 1
    assert sorted(p.name for p in ship.spool.iterdir()) == [SEG1, SEG2]
    state = ship.state()
    assert state["error"] == f"restic backup failed with exit code {rc}"
    assert state["shipped"] == 0 and state["spool_count"] == 2
    assert state["last_success"] == 0


def test_an_empty_spool_exits_0_and_writes_the_state(ship):
    ship.wal(f".{SEG1}.tmp")
    # A proof snapshot was stored 10 minutes ago: none now.
    (ship.status / "shop-db.pitr.json").write_text(json.dumps({"last_proof": int(time.time()) - 600}))
    proc = ship.run(FAKE_ARCH="0 0 3")
    assert proc.returncode == 0, proc.stderr
    assert ship.restic_calls() == []
    state = ship.state()
    assert state["shipped"] == 0 and state["spool_count"] == 0 and state["last_success"] > 0
    assert (ship.spool / f".{SEG1}.tmp").exists()


def test_a_missing_volume_is_a_failure(ship):
    proc = ship.run(FAKE_NO_VOLUME="1")
    assert proc.returncode == 1
    assert "spool volume bay_shop-walspool is not on this host" in ship.state()["error"]
    assert ship.restic_calls() == []


def test_a_postgres_that_does_not_answer_fails_the_run_but_ships(ship):
    ship.wal(SEG1)
    proc = ship.run()
    assert proc.returncode == 1
    state = ship.state()
    assert state["archiver"] is None and state["shipped"] == 1
    assert state["error"].startswith("could not read pg_stat_archiver from Postgres")
    assert state["last_success"] == 0  # backup.pitr_stale follows after 15 minutes


def _old_state(ship: Box, *, last_success_ago: int, failed: int = 0) -> None:
    now = int(time.time())
    (ship.status / "shop-db.pitr.json").write_text(json.dumps({
        "at": now - 120, "first_seen": now - 86400,
        "last_success": now - last_success_ago if last_success_ago else 0,
        "archiver": {"failed_count": failed, "last_failed_time": 0, "archived_count": 1},
    }))


def test_shipping_that_fails_for_15_minutes_alerts_once(ship):
    ship.wal(SEG1)
    _old_state(ship, last_success_ago=16 * 60)
    assert ship.run(FAKE_RESTIC_RC="1", FAKE_ARCH="0 0 1").returncode == 1
    assert ship.alerts() == ["backup.pitr_stale"]
    # The next run within the repeat time stays quiet.
    assert ship.run(FAKE_RESTIC_RC="1", FAKE_ARCH="0 0 1").returncode == 1
    assert ship.alerts() == ["backup.pitr_stale"]
    # A good run clears it, so the next problem alerts at once.
    assert ship.run(FAKE_ARCH="0 0 1").returncode == 0
    assert not (ship.status / ".alerted-shop-db.pitr-stale").exists()


def test_a_short_failure_does_not_alert(ship):
    ship.wal(SEG1)
    _old_state(ship, last_success_ago=4 * 60)
    assert ship.run(FAKE_RESTIC_RC="1", FAKE_ARCH="0 0 1").returncode == 1
    assert ship.alerts() == []


def test_an_old_spool_file_alerts_stale(ship):
    """A file the run could not list (here: a later run will) waits too long."""
    ship.wal(SEG1, age_s=20 * 60)
    _old_state(ship, last_success_ago=60)
    proc = ship.run(FAKE_RESTIC_RC="1", FAKE_ARCH="0 0 1")
    assert proc.returncode == 1
    assert ship.alerts() == ["backup.pitr_stale"]
    assert "shipping behind: the oldest WAL file waits in the spool for 20 minutes" in proc.stderr


def test_a_rising_failed_count_alerts_archive_failed(ship):
    _old_state(ship, last_success_ago=60, failed=2)
    assert ship.run(FAKE_ARCH="2 0 5").returncode == 0
    assert ship.alerts() == []
    proc = ship.run(FAKE_ARCH="5 1700000000 5")
    assert proc.returncode == 0
    assert ship.alerts() == ["backup.pitr_archive_failed"]
    # The journal says it on every run, with no recipient and when rate limited
    # (found live: a test fleet had no recipient, and the journal showed nothing).
    assert "Postgres failed to archive 3 time(s) since the last check (failed_count 5)" in proc.stderr
    proc = ship.run(FAKE_ARCH="6 1700000100 5")
    assert proc.returncode == 0
    assert ship.alerts() == ["backup.pitr_archive_failed"]  # rate limited
    assert "failed to archive 1 time(s)" in proc.stderr


def test_a_run_that_finds_the_lock_held_leaves(ship):
    lock = ship.root / "run" / "shop-db.ship.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    ship.wal(SEG1)
    holder = subprocess.Popen(["flock", str(lock), "sleep", "5"])
    try:
        time.sleep(0.3)
        proc = ship.run(FAKE_ARCH="0 0 1")
    finally:
        holder.kill()
    assert proc.returncode == 0
    assert "still holds the lock" in proc.stdout
    assert (ship.spool / SEG1).exists()


# ── base backup ─────────────────────────────────────────────────────────────


@pytest.fixture
def base(tmp_path) -> Box:
    return Box(tmp_path, "pitr-base.sh.j2")


def test_a_base_backup_runs_pg_basebackup_through_restic_then_forgets(base):
    proc = base.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    calls = base.restic_calls()
    backup = calls[0]
    assert "--stdin-filename base.tar" in backup and "--tag base" in backup
    assert "--host bay-pitr" in backup and "--stdin-from-command --" in backup
    assert backup.endswith(
        "docker exec -u postgres shop-db timeout -k 60 19800 pg_basebackup -h /var/run/postgresql -U shop "
        "-D - -Ft -X none -c spread --max-rate 50M --no-manifest")
    assert "--tag=image:" not in backup and "could not read the image" in proc.stderr
    forgets = [c for c in calls if c.startswith("restic forget")]
    assert forgets == [
        "restic forget --tag base --group-by  --keep-within 8d --retry-lock 15m",
        "restic forget --tag wal --tag walproof --group-by  --keep-within 9d --retry-lock 15m",
    ]
    assert not [c for c in calls if " prune" in c]
    status = json.loads((base.status / "shop-db.pitr-base.json").read_text())
    assert status["bytes"] == 5000 and status["snapshot"] == "1a2b3c4d"
    assert base.alerts() == []
    assert not (base.root / "locks" / "shop-db-pitr-base.lock").exists()


def test_the_base_is_tagged_with_image_version_and_segment_size(base):
    proc = base.run(FAKE_IMAGE="postgres:17.2-alpine", FAKE_META="17\n16777216")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    backup = base.restic_calls()[0]
    assert "--tag=image:postgres:17.2-alpine --tag=pg:17 --tag=walseg:16777216" in backup
    assert "WARNING" not in proc.stderr


@pytest.mark.parametrize("image, meta", [("bad image;rm", "17\n16777216"), ("postgres:17", "x\n1")])
def test_an_odd_image_or_version_leaves_the_tag_out(base, image, meta):
    proc = base.run(FAKE_IMAGE=image, FAKE_META=meta)
    assert proc.returncode == 0
    backup = base.restic_calls()[0]
    if ";" in image:
        assert "image:" not in backup and "--tag=pg:17" in backup
    else:
        assert "--tag=image:postgres:17" in backup and "pg:" not in backup


def test_a_failed_base_backup_alerts_and_forgets_nothing(base):
    proc = base.run(FAKE_DUMP_FAIL="1")
    assert proc.returncode == 1
    assert "pg_basebackup failed with exit code 1, no snapshot stored" in proc.stdout
    assert base.alerts() == ["backup.pitr_base_failed"]
    assert not [c for c in base.restic_calls() if c.startswith("restic forget")]
    assert not (base.status / "shop-db.pitr-base.json").exists()


@pytest.mark.parametrize("status", ["124", "143", "137"])
def test_a_base_backup_that_hangs_is_stopped_and_alerts(base, status):
    """timeout inside the container ends a hang below TimeoutStartSec of the unit."""
    proc = base.run(FAKE_DUMP_FAIL=status)
    assert proc.returncode == 1
    assert (f"pg_basebackup did not end within 19800 seconds and was stopped (exit {status})"
            in proc.stdout)
    assert base.alerts() == ["backup.pitr_base_failed"]
    assert not [c for c in base.restic_calls() if c.startswith("restic forget")]


@pytest.mark.parametrize("unit_s, margin_s, limit", [(21600, 1800, 19800), (3600, 600, 3000),
                                                      (600, 580, 300)])
def test_the_pg_basebackup_limit_stays_below_the_unit_limit(tmp_path, unit_s, margin_s, limit):
    ctx = _ctx(tmp_path)
    ctx.update(backup_pitr_base_timeout_seconds=unit_s, backup_pitr_base_margin_seconds=margin_s)
    text = _render("pitr-base.sh.j2", tmp_path, **ctx)
    assert f"DUMP_LIMIT={limit}\n" in text
    unit = _unit("bay-pitr-base@.service.j2", backup_pitr_dir="/x",
                 backup_pitr_base_timeout_seconds=unit_s)
    assert f"TimeoutStartSec={unit_s}\n" in unit
    assert limit < unit_s


def test_a_tiny_base_snapshot_is_a_failure(base):
    proc = base.run(FAKE_SIZE="10")
    assert proc.returncode == 1
    assert base.alerts() == ["backup.pitr_base_failed"]


# ── units and tasks ─────────────────────────────────────────────────────────


def _unit(name: str, **ctx) -> str:
    env = make_ansible_env(_TEMPLATES)
    return env.get_template(name).render(ansible_managed="test", **ctx)


def test_the_timers():
    ship = _unit("bay-pitr-ship@.timer.j2")
    assert "OnCalendar=*-*-* *:00/5:00" in ship and "Persistent=true" in ship
    assert "RandomizedDelaySec=20" in ship
    base = _unit("bay-pitr-base@.timer.j2", t={"name": "shop-db", "base_hour": 4})
    assert "OnCalendar=*-*-* 04:00:00 UTC" in base and "Persistent=true" in base
    assert "Sun *-*-* 06:30:00" in _unit("bay-pitr-maintenance@.timer.j2")


@pytest.mark.parametrize("unit, script", [
    ("bay-pitr-ship@.service.j2", "ship"), ("bay-pitr-base@.service.j2", "base"),
    ("bay-pitr-maintenance@.service.j2", "maintenance"),
])
def test_the_services_run_root_owned_scripts(unit, script):
    text = _unit(unit, backup_pitr_dir="/usr/local/lib/bay-pitr",
                 backup_pitr_ship_timeout="30min", backup_pitr_base_timeout_seconds=21600)
    assert f"ExecStart=/usr/local/lib/bay-pitr/{script}-%i.sh" in text
    assert "User=" not in text  # root: the spool lies in the Docker data root


def test_the_env_file_holds_the_pitr_key():
    text = _unit("pitr.env.j2", t={"name": "shop-db", "repo": "s3:x/y/shop-db-pitr"},
                 backup_restic_password="pw", backup_pitr_s3_access_key_id="pitr-id",
                 backup_pitr_s3_secret_access_key="pitr-secret")
    assert "export RESTIC_REPOSITORY=s3:x/y/shop-db-pitr" in text
    assert "export AWS_ACCESS_KEY_ID=pitr-id" in text


def test_the_pitr_key_defaults_to_the_backup_key():
    defaults = yaml.safe_load((_REPO_ROOT / "roles" / "backup" / "defaults" / "main.yml").read_text())
    assert defaults["backup_pitr_s3_access_key_id"] == "{{ backup_s3_access_key_id }}"
    assert defaults["backup_pitr_s3_secret_access_key"] == "{{ backup_s3_secret_access_key }}"


def test_pitr_files_are_root_owned():
    tasks = yaml.safe_load((_TASKS / "pitr.yml").read_text())
    for t in tasks:
        mod = t.get("ansible.builtin.template") or t.get("ansible.builtin.file")
        if mod and "owner" in mod:
            assert mod["owner"] == "root", t["name"]


def test_the_teardown_keeps_the_repo_and_the_volume():
    text = (_TASKS / "pitr_teardown.yml").read_text()
    body = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    for word in ("restic", "forget", "volume rm", "docker", "walspool"):
        assert word not in body, word


def test_the_manifest_records_pitr_and_drops_only_recorded_targets():
    main = (_TASKS / "main.yml").read_text()
    assert "selectattr('pitr', 'defined')" in main
    assert "'pitr': {'keep_days'" in main
    assert "include_tasks: pitr_teardown.yml" in main


def test_the_deploy_waits_for_a_running_base_backup():
    text = (_REPO_ROOT / "roles" / "deploy_stack" / "tasks" / "main.yml").read_text()
    assert "_pitr_base_locks" in text and "-pitr-base" in text


def test_the_scratch_restore_switches_archiving_off():
    text = (_TASKS / "restore_scratch.yml").read_text()
    assert "_scratch_no_archive" in text and "archive_mode=off" in text


# ── the resolver and the manifest, in a real ansible-playbook ───────────────


def _resolve_tasks() -> list[dict]:
    tasks = yaml.safe_load((_TASKS / "resolve.yml").read_text())
    names = {"Start the list of backup targets of this host",
             "Resolve backup configuration for each accessory",
             "Resolve the PITR targets of this host"}
    return [t for t in tasks if t["name"] in names]


_PITR = {"keep_days": 7, "base_hour": 4, "spool_volume": "shop-walspool",
         "container": "shop-db", "db_user": "shop", "project": "shop"}


def test_the_resolver_lists_the_pitr_targets(tmp_path):
    from test_backup_volumes import ROLE_VARS, _run

    accessories = {
        "shop-db": {"image": "postgres:17", "backup": {"method": "pg_dump", "pitr": _PITR}},
        "blog-db": {"image": "postgres:17", "backup": {"method": "pg_dump"}},
        "cache": {"image": "redis:7"},
    }
    got = _run(tmp_path, _resolve_tasks(), {**ROLE_VARS, "active_accessories": accessories},
               "{'targets': _pitr_targets, 'entries': _backup_accessories}")
    assert got["targets"] == [{
        "name": "shop-db", "container": "shop-db", "db_user": "shop", "keep_days": 7,
        "base_hour": 4, "volume": "bay_shop-walspool",
        "repo": "s3:s3.example.com/bucket/backups/eu-1/shop-db-pitr",
    }]
    assert [e["pitr"] for e in got["entries"]] == [_PITR, {}]


def test_the_manifest_drops_only_recorded_pitr_targets(tmp_path):
    from test_backup_volumes import ROLE_VARS, _run

    main = yaml.safe_load((_TASKS / "main.yml").read_text())
    find = next(t for t in main if t["name"] == "Find the recorded PITR targets that left the config")
    old = [{"name": "shop-db", "pitr": {"keep_days": 7}}, {"name": "blog-db"},
           {"name": "gone-db", "pitr": {"keep_days": 3}}]
    got = _run(tmp_path, [find], {
        **ROLE_VARS,
        "_backup_old_manifest": {"content": base64.b64encode(json.dumps(old).encode()).decode()},
        "_pitr_targets": [{"name": "shop-db"}],
    }, "_pitr_dropped")
    # blog-db never had pitr: its units are not PITR units.
    assert got == ["gone-db"]



# ── the deploy refuses pitr without backup_enabled ─────────────────────────


def _deploy_guard():
    tasks = yaml.safe_load((_REPO_ROOT / "roles" / "deploy_stack" / "tasks" / "validate.yml").read_text())
    return next(t for t in tasks if t["name"] == "Refuse pitr on a host that does not run backups")


@pytest.mark.parametrize("enabled, ok", [(None, False), (False, False), (True, True)])
def test_the_deploy_stops_before_postgres_gets_archive_mode(tmp_path, enabled, ok):
    from test_backup_volumes import _run

    variables = {"active_accessories": {
        "shop-db": {"image": "postgres:17", "backup": {"method": "pg_dump", "pitr": {"keep_days": 7}}},
        "cache": {"image": "redis:7"}}}
    if enabled is not None:
        variables["backup_enabled"] = enabled
    if ok:
        assert _run(tmp_path, [_deploy_guard()], variables, "'passed'") == "passed"
    else:
        with pytest.raises(AssertionError, match="shop-db set pitr"):
            _run(tmp_path, [_deploy_guard()], variables, "'passed'")


def test_the_deploy_guard_ignores_a_box_without_pitr(tmp_path):
    from test_backup_volumes import _run

    variables = {"active_accessories": {"db": {"image": "postgres:17", "backup": {"method": "pg_dump"}}}}
    assert _run(tmp_path, [_deploy_guard()], variables, "'passed'") == "passed"


def test_the_deploy_guard_runs_before_any_container_changes():
    text = (_REPO_ROOT / "roles" / "deploy_stack" / "tasks" / "main.yml").read_text()
    assert text.index("include_tasks: validate.yml") < text.index("Wait for active backups")



# ── the WAL position tag (the proof of a restore time) ─────────────────────


def test_each_snapshot_records_the_wal_position_read_before_the_listing(ship):
    ship.wal(SEG1)
    proc = ship.run(FAKE_ARCH="0 0 1", FAKE_POS="1767225600\n000000010000000000000003")
    assert proc.returncode == 0, proc.stderr
    backup = next(c for c in ship.restic_calls() if c.startswith("restic backup"))
    assert "--tag cur:000000010000000000000003@1767225600" in backup
    calls = ship.calls.read_text().splitlines()
    pos = next(i for i, c in enumerate(calls) if "pg_walfile_name" in c)
    assert pos < calls.index(backup)
    # The time is read before the position, in the same psql call.
    line = calls[pos]
    assert line.index("clock_timestamp") < line.index("pg_current_wal_lsn")


@pytest.mark.parametrize("pos", ["", "1767225600", "abc\n000000010000000000000003",
                                 "1767225600\n0000000100000000000000ZZ",
                                 "1767225600\n000000010000000000000003\nextra"])
def test_a_failed_or_odd_position_query_ships_without_a_tag_and_fails(ship, pos):
    ship.wal(SEG1)
    proc = ship.run(FAKE_ARCH="0 0 1", FAKE_POS=pos)
    assert proc.returncode == 1
    backup = next(c for c in ship.restic_calls() if c.startswith("restic backup"))
    assert "cur:" not in backup
    assert "could not read the WAL position" in proc.stderr
    assert not list(ship.spool.iterdir())  # the files still ship
    state = ship.state()
    assert state["error"].startswith("could not read the WAL position from Postgres")
    assert state["last_success"] == 0


def test_a_backlog_ships_in_batches_of_64(ship):
    names = [f"0000000100000000000000{n:02X}" for n in range(1, 151)]
    ship.wal(*names)
    proc = ship.run(FAKE_ARCH="0 0 1")
    assert proc.returncode == 0, proc.stderr
    assert [len(b) for b in ship.shipped()] == [64, 64, 22]
    assert [Path(p).name for b in ship.shipped() for p in b] == names
    assert not list(ship.spool.iterdir())
    assert "shipped 150 file(s) in 3 snapshot(s)" in proc.stdout


def test_a_failed_batch_keeps_its_files_and_the_later_ones(ship):
    names = [f"0000000100000000000000{n:02X}" for n in range(1, 101)]
    ship.wal(*names)
    proc = ship.run(FAKE_ARCH="0 0 1", FAKE_RESTIC_RCS="0 1")
    assert proc.returncode == 1
    assert sorted(p.name for p in ship.spool.iterdir()) == names[64:]
    assert ship.state()["shipped"] == 64


def test_a_lock_error_gets_one_retry_after_unlock(ship):
    ship.wal(SEG1)
    proc = ship.run(FAKE_ARCH="0 0 1", FAKE_RESTIC_RCS="11 0")
    assert proc.returncode == 0, proc.stderr
    calls = [c.split()[1] for c in ship.restic_calls()]
    assert calls == ["backup", "unlock", "backup"]
    assert not list(ship.spool.iterdir())


def test_the_run_stops_starting_batches_after_its_budget(tmp_path):
    box = Box(tmp_path, "pitr-ship.sh.j2")
    ctx = _ctx(tmp_path)
    ctx["backup_pitr_ship_budget_seconds"] = 0
    box.script.write_text(_render("pitr-ship.sh.j2", tmp_path, **ctx))
    box.wal(SEG1)
    proc = box.run(FAKE_ARCH="0 0 1")
    assert proc.returncode == 0, proc.stderr
    assert "time budget used, 1 file(s) wait for the next run" in proc.stdout
    assert (box.spool / SEG1).exists()


def test_a_stale_temporary_file_goes_after_an_hour(ship):
    ship.wal(f".{SEG1}.tmp", age_s=2 * 3600)
    ship.wal(f".{SEG2}.tmp", age_s=60)
    assert ship.run(FAKE_ARCH="0 0 1").returncode == 0
    assert sorted(p.name for p in ship.spool.iterdir()) == [f".{SEG2}.tmp"]


def test_the_state_has_spool_bytes_and_free_disk(ship):
    ship.wal(f".{SEG2}.tmp")
    (ship.spool / SEG1).write_text("x" * 1000)
    proc = ship.run(FAKE_ARCH="0 0 1", FAKE_RESTIC_RC="1", FAKE_FREE_PCT="40")
    assert proc.returncode == 1
    state = ship.state()
    assert state["spool_bytes"] == 1000 and state["free_disk_pct"] == 40


def test_low_free_disk_alerts_stale(ship):
    proc = ship.run(FAKE_ARCH="0 0 1", FAKE_FREE_PCT="7")
    assert ship.alerts() == ["backup.pitr_stale"]
    assert "has only 7% free" in proc.stderr
    assert "has only 7% free" in ship.log.read_text()


def test_an_idle_run_stores_a_proof_snapshot_once_an_hour(ship):
    now = int(time.time())
    proc = ship.run(FAKE_ARCH="0 0 1", FAKE_POS=f"{now}\n000000010000000000000007")
    assert proc.returncode == 0, proc.stderr
    (proof,) = ship.restic_calls()
    assert "--tag walproof --tag shop-db --tag cur:000000010000000000000007@" in proof
    proof_file = ship.root / "run" / "proof" / "shop-db.walproof"
    assert str(proof_file) in proof
    assert proof_file.read_text() == "000000010000000000000007\n"
    assert ship.state()["last_proof"] == ship.state()["at"]
    # Within the hour: no second proof.
    assert ship.run(FAKE_ARCH="0 0 1").returncode == 0
    assert len(ship.restic_calls()) == 1


def test_a_run_that_ships_counts_as_a_proof(ship):
    ship.wal(SEG1)
    assert ship.run(FAKE_ARCH="0 0 1").returncode == 0
    assert ship.state()["last_proof"] == ship.state()["at"]
    assert not [c for c in ship.restic_calls() if "walproof" in c]


def test_the_archive_alert_keeps_its_mark_while_the_count_stays(ship):
    _old_state(ship, last_success_ago=60, failed=2)
    assert ship.run(FAKE_ARCH="3 1700000000 5").returncode == 0
    assert ship.alerts() == ["backup.pitr_archive_failed"]
    assert ship.run(FAKE_ARCH="3 1700000000 5").returncode == 0
    assert (ship.status / ".alerted-shop-db.pitr-archive").exists()
    # It fails again soon: no second page within the repeat time.
    assert ship.run(FAKE_ARCH="4 1700000100 5").returncode == 0
    assert ship.alerts() == ["backup.pitr_archive_failed"]



def test_a_new_target_gets_its_first_base_at_once_without_blocking():
    tasks = yaml.safe_load((_TASKS / "pitr.yml").read_text())
    names = [t["name"] for t in tasks]
    start = names.index("Start the first base backup of a new PITR target")
    assert names.index("Enable and start the PITR timers") < start
    assert names.index("Read the base backup state of each PITR target") < start
    task = tasks[start]
    assert task["ansible.builtin.command"]["argv"][:3] == ["systemctl", "start", "--no-block"]
    # Only when Postgres already archives: a base without WAL could not be restored.
    assert "item.stdout | trim == 'on'" in task["when"]
    check = tasks[names.index("Check that Postgres archives the WAL of each PITR target without a base")]
    assert check["loop"] == "{{ _pitr_base_state.results | rejectattr('stat.exists') | list }}"
    assert check["failed_when"] is False


def test_the_backup_role_runs_after_the_containers():
    plays = yaml.safe_load((_REPO_ROOT / "deploy.yml").read_text())
    roles = [r["role"] if isinstance(r, dict) else r for p in plays for r in (p.get("roles") or [])]
    assert roles.index("deploy_stack") < roles.index("backup")



@pytest.mark.parametrize("prune_rc", [0, 1])
def test_the_maintenance_records_a_good_prune(tmp_path, prune_rc):
    box = Box(tmp_path, "pitr-maintenance.sh.j2")
    (tmp_path / "bin" / "restic").write_text(
        f'#!/usr/bin/env bash\necho "restic $*" >> "$CALLS"\n[ "$1" = prune ] && exit {prune_rc}\nexit 0\n')
    proc = box.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    state = box.status / "shop-db.pitr-maint.json"
    if prune_rc == 0:
        assert abs(json.loads(state.read_text())["last_prune"] - time.time()) < 60
        assert box.alerts() == []
    else:
        assert not state.exists()
        assert box.alerts() == ["backup.prune_warning"]


# ── review fixes: teardown, the plain deploy guard, the first base, the proof ──


def test_the_teardown_removes_the_maintenance_state_and_the_proof_file():
    text = (_TASKS / "pitr_teardown.yml").read_text()
    assert "'.pitr-maint.json'" in text
    assert "backup_pitr_run_dir ~ '/proof/' ~ n ~ '.walproof'" in text


def _deploy_tasks(*names):
    tasks = yaml.safe_load((_REPO_ROOT / "roles" / "deploy_stack" / "tasks" / "validate.yml").read_text())
    return [next(t for t in tasks if t["name"] == n) for n in names]


@pytest.mark.parametrize("rig, timer, ok", [
    (True, "inactive", True),    # bay up / deploy --rig: the backup role installs the timer
    (False, "active", True),     # plain deploy, the timer already runs
    (False, "inactive", False),  # plain deploy, nothing ships the WAL
])
def test_a_plain_deploy_needs_an_active_shipping_timer(tmp_path, monkeypatch, rig, timer, ok):
    import stat

    from test_backup_volumes import _run

    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "systemctl").write_text(f'#!/usr/bin/env bash\necho "$*" >> {tmp_path}/calls\necho {timer}\n'
                                    f'[ {timer} = active ]\n')
    (fake / "systemctl").chmod(0o755 | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{fake}:{os.environ['PATH']}")
    tasks = _deploy_tasks("Note whether this run installs the backup units",
                          "Read the WAL shipping timers of the pitr databases",
                          "Refuse pitr when nothing ships the WAL of this deploy")
    variables = {"backup_enabled": True, "_rig_mode": rig, "active_accessories": {
        "shop-db": {"image": "postgres:17", "backup": {"method": "pg_dump", "pitr": {"keep_days": 7}}},
        "cache": {"image": "redis:7"}}}
    if ok:
        assert _run(tmp_path, tasks, variables, "'passed'") == "passed"
    else:
        with pytest.raises(AssertionError, match="Run bay up or bay deploy --rig first"):
            _run(tmp_path, tasks, variables, "'passed'")
    calls = (tmp_path / "calls").read_text() if (tmp_path / "calls").exists() else ""
    assert ("is-active bay-pitr-ship@shop-db.timer" in calls) is (not rig)


def test_the_box_check_of_a_plan_skips_the_shipping_timer_guard(tmp_path, monkeypatch):
    """bay plan --remote runs --check --tags deploy_stack with
    bay_reconciler_plan_only: a plan that switches pitr on has no timer yet."""
    import stat

    from test_backup_volumes import _run

    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "systemctl").write_text(f'#!/usr/bin/env bash\necho "$*" >> {tmp_path}/calls\necho inactive\nexit 3\n')
    (fake / "systemctl").chmod(0o755 | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{fake}:{os.environ['PATH']}")
    tasks = _deploy_tasks("Note whether this run installs the backup units",
                          "Read the WAL shipping timers of the pitr databases",
                          "Refuse pitr when nothing ships the WAL of this deploy")
    # No backup role in this run (_rig_mode false stands in for --tags
    # deploy_stack), no timer on the box: the plan-only check still passes.
    variables = {"backup_enabled": True, "_rig_mode": False, "bay_reconciler_plan_only": True,
                 "active_accessories": {"shop-db": {"image": "postgres:17", "backup": {
                     "method": "pg_dump", "pitr": {"keep_days": 7}}}}}
    assert _run(tmp_path, tasks, variables, "'passed'") == "passed"
    assert not (tmp_path / "calls").exists()
    # The same run as a real deploy refuses.
    variables["bay_reconciler_plan_only"] = False
    with pytest.raises(AssertionError, match="Run bay up or bay deploy --rig first"):
        _run(tmp_path, tasks, variables, "'passed'")
    for t in tasks[1:]:
        assert "not (bay_reconciler_plan_only | default(false) | bool)" in t["when"]


def test_the_plain_deploy_guard_ignores_a_box_without_pitr(tmp_path):
    from test_backup_volumes import _run

    tasks = _deploy_tasks("Note whether this run installs the backup units",
                          "Read the WAL shipping timers of the pitr databases",
                          "Refuse pitr when nothing ships the WAL of this deploy")
    variables = {"backup_enabled": True, "_rig_mode": False,
                 "active_accessories": {"db": {"image": "postgres:17", "backup": {"method": "pg_dump"}}}}
    assert _run(tmp_path, tasks, variables, "'passed'") == "passed"


def test_the_first_base_waits_up_to_60_seconds_for_postgres_then_warns():
    tasks = yaml.safe_load((_TASKS / "pitr.yml").read_text())
    check = next(t for t in tasks if t["name"] == "Check that Postgres archives the WAL of each PITR target without a base")
    assert check["retries"] * check["delay"] == 60
    assert "== 'on'" in check["until"]
    names = [t["name"] for t in tasks]
    warn = tasks[names.index("Warn when Postgres did not archive in time for the first base backup")]
    assert names.index("Start the first base backup of a new PITR target") < names.index(warn["name"])
    assert "base_hour" in warn["ansible.builtin.debug"]["msg"]
    assert "not (item.rc" in " ".join(warn["when"])


def test_the_position_names_the_file_of_the_last_byte_written():
    text = (_TEMPLATES / "pitr-ship.sh.j2").read_text()
    # At a segment boundary (an idle database after archive_timeout) the
    # position names the next, empty file, which is never archived.
    assert "div((l - '0/0'::pg_lsn) - 1, s)" in text
    assert "SELECT pg_walfile_name(pg_current_wal_lsn())" not in text


def _switches(ship):
    return [c for c in ship.calls.read_text().splitlines() if "pg_switch_wal" in c]


def test_a_wal_file_open_for_two_runs_is_switched_out(ship):
    """An idle database can leave standby snapshots in a file that
    archive_timeout never switches out; a restore after its start needs it."""
    now = int(time.time())
    pos = f"{now}\n000000010000000000000007 open"
    assert ship.run(FAKE_ARCH="0 0 1", FAKE_POS=pos).returncode == 0
    assert ship.state()["cur_wal"] == "000000010000000000000007"
    assert _switches(ship) == []
    proc = ship.run(FAKE_ARCH="0 0 1", FAKE_POS=pos)
    assert proc.returncode == 0
    (switch,) = _switches(ship)
    # The open flag comes with the position: the switch query is the bare call.
    assert switch.endswith("-c SELECT pg_switch_wal()")
    assert "switched out the idle WAL file 000000010000000000000007" in proc.stdout
    assert ship.state()["switch_error"] is None


def test_a_closed_wal_file_is_never_switched(ship):
    """A user with only REPLICATION cannot call pg_switch_wal at all: a file
    that Postgres no longer writes needs no call."""
    now = int(time.time())
    for pos in (f"{now}\n000000010000000000000007 closed", f"{now}\n000000010000000000000007 closed",
                f"{now}\n000000010000000000000007", f"{now}\n000000010000000000000007"):
        assert ship.run(FAKE_ARCH="0 0 1", FAKE_POS=pos).returncode == 0
    assert _switches(ship) == []


def test_a_failed_switch_goes_into_the_state_file(ship):
    now = int(time.time())
    pos = f"{now}\n000000010000000000000007 open"
    ship.run(FAKE_ARCH="0 0 1", FAKE_POS=pos)
    proc = ship.run(FAKE_ARCH="0 0 1", FAKE_POS=pos, FAKE_SWITCH_FAIL="1")
    # The run itself still works: the files shipped and the proof stands.
    assert proc.returncode == 0
    err = ship.state()["switch_error"]
    assert "could not switch out the idle WAL file 000000010000000000000007" in err
    assert "permission denied for function pg_switch_wal" in err
    assert "GRANT EXECUTE ON FUNCTION pg_switch_wal()" in err
    assert "WARNING" in proc.stderr
    # The next good run clears it.
    ship.run(FAKE_ARCH="0 0 1", FAKE_POS=pos)
    assert ship.state()["switch_error"] is None


def test_a_wal_file_that_moved_on_is_not_switched(ship):
    now = int(time.time())
    assert ship.run(FAKE_ARCH="0 0 1", FAKE_POS=f"{now}\n000000010000000000000007 open").returncode == 0
    ship.wal(SEG1)
    assert ship.run(FAKE_ARCH="0 0 1", FAKE_POS=f"{now}\n000000010000000000000008 open").returncode == 0
    assert _switches(ship) == []


def test_a_failed_position_read_never_switches(ship):
    assert ship.run(FAKE_ARCH="0 0 1", FAKE_POS="").returncode == 1
    assert ship.run(FAKE_ARCH="0 0 1", FAKE_POS="").returncode == 1
    assert _switches(ship) == []
