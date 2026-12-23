"""Backup and restore fixes of the 2026-12 audit (P3-02, 03, 18, 19, 21, 22, 23).

- P3-02: a `file` restore puts the archive where the container reads it
  (`docker cp -` into the parent of source_path) and checks one file.
- P3-03: the safety backup before a restore runs no `restic forget --prune`.
- P3-18: a backup timer runs a cron schedule as written (steps, lists, ranges).
- P3-19: a Redis with `appendonly yes` loads the restored data, and a Redis
  with a password can be backed up and restored.
- P3-21: MySQL uses a matching user and password, also from the vault, and the
  password is in no command line.
- P3-22: every live restore holds the restore lock.
- P3-23: a volume restore leaves no newer SQLite side file next to a restored
  database.

The restore tests run the real restore.yml with ansible-playbook on localhost.
Only `become`, the alerts and version.yml are taken out. A fake restic serves
one snapshot and a fake docker keeps the containers in a temp folder. The last
tests use real containers and skip without a container runtime.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(ROOT / "filter_plugins"))

from bay_cron import bay_on_calendar  # noqa: E402
from helpers import make_ansible_env, run_role_tasks  # noqa: E402

ROLE = ROOT / "roles" / "backup"
# A value that a shell would expand or that would end a quoted string.
HOSTILE = "p$(id)`id`\"q'$HOME"


def _exe(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(0o755)
    return path


# ── P3-18: the timer ─────────────────────────────────────────────────────────


def _timer(schedule: str, **extra: Any) -> str:
    env = make_ansible_env(ROLE / "templates")
    env.filters["bay_on_calendar"] = bay_on_calendar
    text = env.get_template("bay-backup@.timer.j2").render(
        ansible_managed="managed", accessory_name="postgres", timer_schedule=schedule, **extra
    )
    [line] = [ln for ln in text.splitlines() if ln.startswith("OnCalendar=")]
    return line.removeprefix("OnCalendar=")


@pytest.mark.parametrize(
    ("schedule", "want"),
    [
        # The plain forms must stay exactly as they were: box time, no zone.
        ("0 2 * * *", "*-*-* 02:00:00"),
        ("0 3 * * 0", "Sun *-*-* 03:00:00"),
        ("0 3 1 * *", "*-*-01 03:00:00"),
        ("0 * * * *", "*-*-* *:00:00"),
        # Each of these became another schedule before.
        ("0 */6 * * *", "*-*-* 00/6:00:00"),
        ("30 2,14 * * *", "*-*-* 02,14:30:00"),
        ("*/30 * * * *", "*-*-* *:00/30:00"),
        ("0 3 * * 1-5", "Mon,Tue,Wed,Thu,Fri *-*-* 03:00:00"),
        ("0 3 1-7 * *", "*-*-01,02,03,04,05,06,07 03:00:00"),
    ],
)
def test_a_backup_timer_runs_the_schedule_as_written(schedule: str, want: str) -> None:
    assert _timer(schedule) == want
    assert _timer(schedule, timer_utc=False) == want
    assert _timer(schedule, timer_utc="False") == want
    # A bay.toml schedule is UTC. Ansible may hand the flag over as text.
    assert _timer(schedule, timer_utc=True) == f"{want} UTC"
    assert _timer(schedule, timer_utc="True") == f"{want} UTC"
    if shutil.which("systemd-analyze"):
        check = subprocess.run(
            ["systemd-analyze", "calendar", want], capture_output=True, text=True
        )
        assert check.returncode == 0, check.stderr


@pytest.mark.parametrize(
    ("schedule", "reason"),
    [
        ("0 3 1 * 1", "both the day of the month and the day of the week"),
        ("0 25 * * *", "hour: 25 is outside 0-23"),
        ("0 3 * *", "has 4 fields"),
        ("@daily", "has 1 fields"),
    ],
)
def test_an_impossible_schedule_names_the_target_and_the_reason(schedule: str, reason: str) -> None:
    with pytest.raises(ValueError, match="postgres") as info:
        _timer(schedule)
    assert reason in str(info.value) and schedule in str(info.value)


def _check_schedules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, targets: list[dict[str, Any]]
) -> subprocess.CompletedProcess[str]:
    monkeypatch.setenv("ANSIBLE_FILTER_PLUGINS", str(ROOT / "filter_plugins"))
    monkeypatch.setenv("ANSIBLE_PYTHON_INTERPRETER", sys.executable)
    return run_role_tasks(
        tmp_path,
        ROLE / "tasks" / "main.yml",
        ["Check that a systemd timer can run each backup schedule"],
        {"backup_enabled": True, "_backup_accessories": targets},
    )


def test_the_role_stops_on_an_impossible_schedule_before_it_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good = {"name": "shop-postgres", "schedule": "0 */6 * * *", "utc": True}
    bad = {"name": "blog-postgres", "schedule": "0 3 1 * 1", "utc": False}
    assert _check_schedules(tmp_path / "a", monkeypatch, [good]).returncode == 0
    proc = _check_schedules(tmp_path / "b", monkeypatch, [good, bad])
    assert proc.returncode != 0
    assert "blog-postgres" in proc.stdout and "day of the week" in proc.stdout
    names = [t["name"] for t in yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())]
    assert names.index("Check that a systemd timer can run each backup schedule") < names.index(
        "Ensure backup directories exist"
    )


# ── the backup script: P3-03, P3-19 (auth), P3-21 ────────────────────────────

SCRIPT_RESTIC = r"""#!/usr/bin/env python3
import json, os, subprocess, sys
args = sys.argv[1:]
with open(os.environ["RESTIC_LOG"], "a") as fh:
    fh.write(json.dumps(args) + "\n")
if args[0] == "backup":
    done = subprocess.run(args[args.index("--") + 1:], stdout=subprocess.PIPE)
    if done.returncode:
        sys.exit("error: Fatal: command failed: exit status %d" % done.returncode)
    print("snapshot 0a1b2c3d saved")
elif args[0] == "stats":
    print(json.dumps({"total_size": 4096}))
"""

# `docker exec [-i] [-e NAME[=value]] <container> <command>`. Like docker, a bare
# `-e NAME` takes the value from the environment of the docker client.
SCRIPT_DOCKER = r"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
env, rest = {}, args[1:]
while rest and rest[0].startswith("-"):
    flag = rest.pop(0)
    if flag == "-e":
        name, eq, value = rest.pop(0).partition("=")
        env[name] = value if eq else os.environ.get(name, "")
with open(os.environ["DOCKER_LOG"], "a") as fh:
    fh.write(json.dumps({"argv": args, "env": env}) + "\n")
if args[0] == "cp":
    print("rdb")
    sys.exit(0)
if os.environ.get("CONTAINER_DOWN"):
    sys.exit("Error response from daemon: container is not running")
if "redis-cli" in rest:
    want, got = os.environ.get("SERVER_PASSWORD", ""), env.get("REDISCLI_AUTH", "")
    if got != want:
        if got:
            sys.stderr.write("AUTH failed: WRONGPASS\n")
        print("NOAUTH Authentication required." if want else "PONG")
        sys.exit(0)
    saved = os.environ["DOCKER_LOG"] + ".saved"
    if rest[-1] == "BGSAVE":
        open(saved, "w").close()
    last = "101" if os.path.exists(saved) else "100"
    print({"PING": "PONG", "LASTSAVE": last}.get(rest[-1], "OK"))
    sys.exit(0)
print("-- dump")
"""


class Script:
    """One rendered backup script, run with a fake docker and a fake restic."""

    def __init__(
        self,
        tmp_path: Path,
        method: str,
        config: dict[str, Any],
        *,
        name: str = "shop-db",
        retain: Any = 14,
        **ctx: Any,
    ) -> None:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        _exe(bin_dir / "docker", SCRIPT_DOCKER)
        restic = _exe(tmp_path / "restic", SCRIPT_RESTIC)
        backup = tmp_path / "backup"
        env = make_ansible_env(ROLE / "templates")
        self.text = env.get_template("backup.sh.j2").render(
            ansible_managed="managed",
            accessory_name=name,
            method=method,
            retain=retain,
            repo="r",
            accessory_config=config,
            inventory_hostname="eu-1",
            backup_scripts_dir=str(backup),
            backup_lock_dir=str(backup / "locks"),
            backup_restic_bin=str(restic),
            docker_monitor_alert_header="",
            docker_monitor_alert_footer="",
            alert_env_path=str(tmp_path / "none.env"),
            **ctx,
        )
        self.path = _exe(tmp_path / "backup.sh", self.text)
        self.tmp = tmp_path
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "RESTIC_PASSWORD": "pw-placeholder",
            "RESTIC_LOG": str(tmp_path / "restic.log"),
            "DOCKER_LOG": str(tmp_path / "docker.log"),
        }

    def run(self, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(self.path)],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=60,
        )

    def _log(self, name: str) -> list[Any]:
        log = self.tmp / name
        return [json.loads(ln) for ln in log.read_text().splitlines()] if log.exists() else []

    def docker(self) -> list[dict[str, Any]]:
        return self._log("docker.log")

    def restic(self) -> list[list[str]]:
        return self._log("restic.log")

    def command_lines(self) -> str:
        """Every argument that `ps` could show during the run."""
        return json.dumps([c["argv"] for c in self.docker()] + self.restic(), ensure_ascii=False)


PG = {"env": {"clear": {"POSTGRES_USER": "app", "POSTGRES_DB": "shop"}}}


@pytest.mark.parametrize("retain", [14, {"daily": 7, "weekly": 4}])
def test_the_safety_backup_forgets_nothing(tmp_path: Path, retain: Any) -> None:
    """The prune could delete the snapshot that the restore chose and has not read yet."""
    box = Script(tmp_path, "pg_dump", PG, retain=retain)
    done = box.run(RESTIC_TAG_EXTRA="pre-restore")
    assert done.returncode == 0, done.stdout + done.stderr
    [backup] = [c for c in box.restic() if c[0] == "backup"]
    assert "pre-restore" in backup
    assert not [c for c in box.restic() if c[0] in ("forget", "prune")]
    assert not (tmp_path / "backup" / "locks" / "shop-db.lock").exists()
    # The status file of a good run is still written.
    assert (tmp_path / "backup" / "status" / "shop-db.json").exists()

    # A normal run applies the policy exactly once.
    assert box.run().returncode == 0
    [forget] = [c for c in box.restic() if c[0] == "forget"]
    assert "--prune" in forget
    assert ("--keep-within" in forget) == (retain == 14)
    assert ("--keep-daily" in forget) == (retain != 14)


@pytest.mark.parametrize(
    ("env", "secrets", "user", "password", "database"),
    [
        # Root and an app user are both set: before, the app user got root's password.
        (
            {
                "clear": {
                    "MYSQL_ROOT_PASSWORD": "root-pw",
                    "MYSQL_USER": "app",
                    "MYSQL_PASSWORD": "app-pw",
                    "MYSQL_DATABASE": "shop",
                }
            },
            {},
            "root",
            "root-pw",
            "shop",
        ),
        # No root password: the app user with its own one.
        ({"clear": {"MYSQL_USER": "app", "MYSQL_PASSWORD": "app-pw"}}, {}, "app", "app-pw", "app"),
        # Only in the vault, as a list (prefixed key) and as a mapping (key as is).
        (
            {"clear": {"MYSQL_USER": "app"}, "secret": ["MYSQL_ROOT_PASSWORD"]},
            {"SHOP_DB_MYSQL_ROOT_PASSWORD": "vault-pw"},
            "root",
            "vault-pw",
            "app",
        ),
        (
            {
                "clear": {"MYSQL_USER": "app", "MYSQL_DATABASE": "shop"},
                "secret": {"MYSQL_PASSWORD": "SHARED_PW"},
            },
            {"SHARED_PW": "vault-pw"},
            "app",
            "vault-pw",
            "shop",
        ),
        (
            {"clear": {"MYSQL_ROOT_PASSWORD": HOSTILE, "MYSQL_DATABASE": "my shop"}},
            {},
            "root",
            HOSTILE,
            "my shop",
        ),
    ],
)
def test_mysqldump_gets_a_matching_user_and_password(
    tmp_path: Path,
    env: dict[str, Any],
    secrets: dict[str, str],
    user: str,
    password: str,
    database: str,
) -> None:
    box = Script(tmp_path, "mysql", {"env": env}, secrets=secrets)
    done = box.run()
    assert done.returncode == 0, done.stdout + done.stderr
    [dump] = [c for c in box.docker() if "mysqldump" in c["argv"]]
    assert dump["env"] == {"MYSQL_PWD": password}
    assert dump["argv"][-3:] == ["-u", user, database]
    # Neither restic nor docker shows the password in its arguments.
    assert password not in box.command_lines()
    assert json.dumps(password, ensure_ascii=False)[1:-1] not in box.command_lines()


@pytest.mark.parametrize(
    ("config", "secrets", "password"),
    [
        ({"command": "redis-server --appendonly yes --requirepass 'cmd-pw'"}, {}, "cmd-pw"),
        ({"command": ["redis-server", "--requirepass", HOSTILE]}, {}, HOSTILE),
        ({"env": {"clear": {"REDIS_PASSWORD": "env-pw"}}}, {}, "env-pw"),
        # A shell reference in the command is not the password.
        (
            {
                "command": 'sh -c "redis-server --requirepass $REDIS_PASSWORD"',
                "env": {"secret": ["REDIS_PASSWORD"]},
            },
            {"SHOP_DB_REDIS_PASSWORD": "vault-pw"},
            "vault-pw",
        ),
        (
            {"env": {"secret": {"VALKEY_PASSWORD": "CACHE_PW"}}},
            {"CACHE_PW": "vault-pw"},
            "vault-pw",
        ),
    ],
)
def test_a_redis_with_a_password_can_be_backed_up(
    tmp_path: Path, config: dict[str, Any], secrets: dict[str, str], password: str
) -> None:
    box = Script(tmp_path, "redis", config, secrets=secrets)
    done = box.run(SERVER_PASSWORD=password)
    assert done.returncode == 0, done.stdout + done.stderr
    calls = [c for c in box.docker() if "redis-cli" in c["argv"]]
    assert [c["argv"][-1] for c in calls] == ["PING", "LASTSAVE", "BGSAVE", "LASTSAVE"]
    assert [c["env"].get("REDISCLI_AUTH") for c in calls] == [None, password, password, password]
    assert password not in box.command_lines()
    assert [c["argv"] for c in box.docker()][-1] == ["cp", "shop-db:/data/dump.rdb", "-"]


def test_a_redis_that_asks_for_no_password_gets_none(tmp_path: Path) -> None:
    """REDIS_PASSWORD can be in the env of a server without requirepass. It refuses AUTH."""
    box = Script(tmp_path, "redis", {"env": {"clear": {"REDIS_PASSWORD": "unused"}}})
    done = box.run()
    assert done.returncode == 0, done.stdout + done.stderr
    assert not [c for c in box.docker() if c["env"]]


@pytest.mark.parametrize(
    ("env", "text"),
    [
        ({"SERVER_PASSWORD": "other"}, "asks for a password"),
        ({"CONTAINER_DOWN": "1"}, "redis-cli failed"),
    ],
)
def test_a_redis_backup_that_cannot_start_says_why(
    tmp_path: Path, env: dict[str, str], text: str
) -> None:
    """Before, no password meant a wait of 120 s, and a stopped container ended without a word."""
    box = Script(tmp_path, "redis", {"env": {"clear": {}}})
    done = box.run(**env)
    assert done.returncode == 1
    assert "ERROR:" in done.stdout and text in done.stdout
    assert box.restic() == []


# ── the restore playbook ─────────────────────────────────────────────────────

FAKE_RESTIC = r"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ["LOG"], "a") as fh:
    fh.write(json.dumps({"tool": "restic", "argv": args,
                         "locked": os.path.exists(os.environ["LOCK_FILE"])}) + "\n")
if args[0] == "snapshots":
    print(json.dumps([{"short_id": "ab12cd34", "id": "ab12cd34ff", "time": "2026-01-02T03:04:05Z",
                       "paths": [os.environ["SNAPSHOT_PATH"]], "tags": []}]))
elif args[0] == "dump":
    assert args[1:3] == ["ab12cd34", os.environ["SNAPSHOT_PATH"]], args
    if os.environ.get("DUMP_FAILS"):
        sys.exit("Fatal: unable to open repository: connection refused")
    sys.stdout.buffer.write(open(os.environ["SNAPSHOT_FILE"], "rb").read())
else:
    sys.exit(97)
"""

# A docker with one container, `$ACCESSORY`, whose root folder is $CONTAINER_ROOT,
# and the helper container of restore-redis-aof.sh, which shares its /data.
FAKE_DOCKER = r"""#!/usr/bin/env python3
import json, os, posixpath, subprocess, sys, tarfile
args = sys.argv[1:]
root, name = os.environ["CONTAINER_ROOT"], os.environ["ACCESSORY"]
def host(path):
    return os.path.join(root, path.lstrip("/"))
def log(**extra):
    with open(os.environ["LOG"], "a") as fh:
        fh.write(json.dumps({"tool": "docker", "argv": args,
                             "locked": os.path.exists(os.environ["LOCK_FILE"]), **extra}) + "\n")
if args[0] == "cp" and args[1] == "-":
    log()
    target = host(args[2].split(":", 1)[1])
    if os.environ.get("CP_LANDS_ELSEWHERE"):
        target = host("/elsewhere")
        os.makedirs(target)
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|*") as tar:
        tar.extractall(target, filter="data")
    sys.exit(0)
if args[0] == "cp":
    path = args[1].split(":", 1)[1]
    if not os.path.exists(host(path)):
        sys.exit("Error response from daemon: Could not find the file " + path)
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as tar:
        tar.add(host(path), arcname=posixpath.basename(path))
    sys.exit(0)
if args[0] == "volume":
    print(host("/data"))
    sys.exit(0)
if args[0] == "ps":
    print(os.environ.get("RUNNING", name))
    sys.exit(0)
if args[0] in ("inspect", "container"):
    fmt = args[args.index("--format") + 1]
    print({"{{.Image}}": "sha256:feed", "{{.Config.User}}": "", "{{.State.Running}}": "true",
           "{{.State.ExitCode}}": "0"}.get(fmt, name))
    sys.exit(0)
if args[0] == "run" and "--entrypoint" in args:
    log()
    script = args[args.index("-ec") + 1].replace("cd /data", "cd " + host("/data"))
    sys.exit(subprocess.run(["sh", "-ec", script] + args[args.index("-ec") + 2:]).returncode)
if args[0] != "exec":
    log()
    sys.exit(0)
env, flags, rest = {}, [], args[1:]
while rest[0].startswith("-"):
    flag = rest.pop(0)
    flags.append(flag)
    if flag == "-e":
        key, eq, value = rest.pop(0).partition("=")
        env[key] = value if eq else os.environ.get(key, "")
container, cmd = rest[0], rest[1:]
got = sys.stdin.read() if "-i" in flags and len(cmd) == 1 or cmd[0] == "mysql" else ""
log(env=env, container=container, cmd=cmd, stdin=got)
if cmd[0] == "mysql":
    if os.environ.get("MYSQL_FAILS"):
        sys.exit("ERROR 1045 (28000): Access denied for user")
    sys.exit(0)
assert cmd[0] == "redis-cli", cmd
helper = container != name
want = "" if helper else os.environ.get("SERVER_PASSWORD", "")
if env.get("REDISCLI_AUTH", "") != want:
    print("NOAUTH Authentication required.")
    sys.exit(0)
if got:
    print(os.environ.get("REDIS_SETTINGS", "ERR unknown command 'CONFIG'"))
elif cmd[1:] == ["PING"]:
    print("PONG")
elif cmd[1:] == ["INFO", "keyspace"]:
    keys = os.environ["HELPER_KEYS"] if helper else os.environ["LIVE_KEYS"]
    print("# Keyspace\r\ndb0:keys=%s,expires=0,avg_ttl=0\r" % keys)
elif cmd[1:] == ["INFO", "persistence"]:
    if os.environ.get("REWRITE_FAILS"):
        print("aof_enabled:0\r\naof_last_bgrewrite_status:err\r")
    else:
        print("aof_enabled:1\r\naof_rewrite_in_progress:0\r\naof_rewrite_scheduled:0\r\n"
              "aof_last_bgrewrite_status:ok\r")
elif cmd[1:] == ["CONFIG", "SET", "appendonly", "yes"]:
    os.makedirs(host("/data/appendonlydir"), exist_ok=True)
    open(host("/data/appendonlydir/new"), "w").close()
    print("OK")
"""

AOF_ON = (
    "appendonly\nyes\nappendfilename\nappendonly.aof\nappenddirname\nappendonlydir\ndatabases\n32"
)
AOF_OFF = AOF_ON.replace("yes", "no")
OLD, NEW = 1_700_000_000, 1_760_000_000


def _tar(files: dict[str, bytes], mtime: int = OLD) -> bytes:
    """An archive as `docker cp <container>:<path> -` writes it."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.mtime = mtime
            if name.endswith("/"):
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(info)
                continue
            info.size, info.mode = len(data), 0o644
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _strip(node: Any) -> Any:
    """The play without `become` and without the alert role."""
    if isinstance(node, dict):
        return {
            k: _strip(v)
            for k, v in node.items()
            if k not in ("become", "become_user", "vars_files")
        }
    if isinstance(node, list):
        return [
            _strip(v)
            for v in node
            if not (
                isinstance(v, dict)
                and (v.get("ansible.builtin.include_role") or {}).get("name") == "alert_channel"
            )
        ]
    return node


class Restore:
    """restore.yml on localhost with one accessory (or volume), a fake docker and restic."""

    def __init__(self, tmp_path: Path, name: str, snapshot_path: str, snapshot: bytes) -> None:
        self.tmp, self.name = tmp_path, name
        self.root = tmp_path / "container"
        (self.root / "data").mkdir(parents=True)
        self.stack = tmp_path / "stack"
        scripts = self.stack / "backup"
        scripts.mkdir(parents=True)
        self.lock = scripts / "locks" / f"restore-{name}.lock"
        self.log = tmp_path / "log"
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        _exe(bin_dir / "docker", FAKE_DOCKER)
        restic = _exe(bin_dir / "restic", FAKE_RESTIC)
        _exe(
            scripts / f"backup-{name}.sh",
            "#!/bin/sh\n"
            'printf \'{"tool": "backup", "argv": ["%s"]}\\n\' "$RESTIC_TAG_EXTRA" >> "$LOG"\n',
        )
        (tmp_path / "snapshot").write_bytes(snapshot)
        (tmp_path / "roles").symlink_to(ROOT / "roles")
        play = _strip(yaml.safe_load((ROOT / "restore.yml").read_text()))
        play[0].pop("gather_subset")
        play[0]["gather_facts"] = False  # no task of the play reads a fact
        (tmp_path / "play.yml").write_text(yaml.safe_dump(play))
        (tmp_path / "ansible.cfg").write_text("[defaults]\n")
        self.vars: dict[str, Any] = {
            "accessory": name,
            "app_user": os.environ.get("USER", "root"),
            "stack_dir": str(self.stack),
            "stack_name": "bay",
            "backup_restic_bin": str(restic),
            "confirm": "yes",
            "accessories": {},
            "secrets": {},
            "ansible_connection": "local",
        }
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "LOG": str(self.log),
            "LOCK_FILE": str(self.lock),
            "ACCESSORY": name,
            "CONTAINER_ROOT": str(self.root),
            "SNAPSHOT_FILE": str(tmp_path / "snapshot"),
            "SNAPSHOT_PATH": snapshot_path,
            "BAY_RESTORE_AOF_POLL": "0",
            "ANSIBLE_CONFIG": str(tmp_path / "ansible.cfg"),
            "ANSIBLE_NOCOLOR": "1",
            "ANSIBLE_LOCALHOST_WARNING": "0",
            "ANSIBLE_INVENTORY_UNPARSED_WARNING": "0",
            "ANSIBLE_PYTHON_INTERPRETER": sys.executable,
            "ANSIBLE_FILTER_PLUGINS": str(ROOT / "filter_plugins"),
            "ANSIBLE_PIPELINING": "1",
        }

    def write(self, files: dict[str, str], mtime: int = NEW) -> None:
        for name, text in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            os.utime(path, (mtime, mtime))

    def read(self, name: str) -> str | None:
        path = self.root / name
        return path.read_text() if path.is_file() else None

    def files(self) -> dict[str, str]:
        return {
            str(p.relative_to(self.root)): p.read_text()
            for p in sorted(self.root.rglob("*"))
            if p.is_file()
        }

    def run(
        self, *flags: str, extra: dict[str, Any] | None = None, **env: str
    ) -> subprocess.CompletedProcess[str]:
        (self.tmp / "vars.json").write_text(json.dumps({**self.vars, **(extra or {})}))
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "ansible.cli.playbook",
                "-i",
                "localhost,",
                *flags,
                "-e",
                f"@{self.tmp / 'vars.json'}",
                str(self.tmp / "play.yml"),
            ],
            cwd=self.tmp,
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=300,
        )

    def calls(self) -> list[dict[str, Any]]:
        return (
            [json.loads(ln) for ln in self.log.read_text().splitlines()]
            if self.log.exists()
            else []
        )

    def steps(self) -> list[str]:
        """What happened, in order, one short text per call."""
        out = []
        for c in self.calls():
            argv = [a.replace(self.name, "ACC") for a in c["argv"]]
            if c["tool"] != "docker":
                out.append(f"{c['tool']} {argv[0]}")
            elif argv[0] == "run":
                kind = "helper script" if "--entrypoint" in argv else "one-shot server"
                out.append(f"run {kind}")
            elif argv[0] == "exec":
                out.append(
                    " ".join(
                        [
                            c["container"].replace(self.name, "ACC"),
                            *c["cmd"][:3],
                            *(["<stdin"] if c["stdin"] else []),
                        ]
                    )
                )
            else:
                out.append(" ".join(argv))
        return out


def _run_together(cases: list[tuple[Restore, dict[str, str]]]) -> list[tuple[int, str]]:
    """Run independent restores at the same time: (exit code, output) for each."""
    with ThreadPoolExecutor(max_workers=4) as pool:
        runs = list(pool.map(lambda case: case[0].run(**case[1]), cases))
    return [(r.returncode, r.stdout[-4000:] + r.stderr[-2000:]) for r in runs]


# ── P3-02: a file restore ────────────────────────────────────────────────────


def _file_restore(tmp_path: Path, source_path: str | None, files: dict[str, bytes]) -> Restore:
    box = Restore(tmp_path, "shop-files", "/shop-files.tar", _tar(files))
    backup: dict[str, Any] = {"method": "file"}
    if source_path is not None:
        backup["source_path"] = source_path
    box.vars["accessories"] = {"shop-files": {"image": "example/files:1", "backup": backup}}
    return box


DATA = {"data/": b"", "data/app.db": b"snapshot", "data/sub/": b"", "data/sub/a.txt": b"snapshot a"}


FILE_CASES: list[tuple[str | None, dict[str, bytes], str, str]] = [
    # source_path, the archive, where it must go, the folder of the files
    (None, DATA, "/", "data"),
    ("/data/", DATA, "/", "data"),
    ("/srv/app/data", DATA, "/srv/app", "srv/app/data"),
    # `docker cp <c>:/data/. -` writes `./...`, so the folder is not in the archive.
    ("/data/.", {k.replace("data/", "./", 1): v for k, v in DATA.items()}, "/data", "data"),
    # One file, not a folder.
    ("/data/app.db", {"app.db": b"snapshot"}, "/data", "data"),
]


def test_a_file_restore_replaces_the_live_files(tmp_path: Path) -> None:
    boxes = []
    for number, (source_path, files, _, prefix) in enumerate(FILE_CASES):
        folder = tmp_path / str(number)
        folder.mkdir()
        box = _file_restore(folder, source_path, files)
        box.write({f"{prefix}/app.db": "live and newer", f"{prefix}/other.txt": "kept"})
        boxes.append(box)
    results = _run_together([(box, {}) for box in boxes])
    for (source_path, _, target, prefix), box, (code, output) in zip(
        FILE_CASES, boxes, results, strict=True
    ):
        assert code == 0, (source_path, output)
        assert box.read(f"{prefix}/app.db") == "snapshot", source_path
        assert box.read(f"{prefix}/other.txt") == "kept", source_path
        # The old bug: the files were in <path>/data and the live ones did not change.
        assert not [f for f in box.files() if "data/data" in f], source_path
        steps = box.steps()
        # `restic dump | docker cp -`: the two ends of one pipe start in any order.
        assert steps[:3] == ["restic snapshots", "backup pre-restore", "stop ACC"], source_path
        assert sorted(steps[3:5]) == [f"cp - ACC:{target}", "restic dump"], source_path
        assert steps[5:] == ["start ACC"], source_path


def test_a_file_restore_starts_the_container_again_when_the_dump_fails(tmp_path: Path) -> None:
    box = _file_restore(tmp_path, "/data", DATA)
    box.write({"data/app.db": "live"})
    done = box.run(DUMP_FAILS="1")
    assert done.returncode != 0
    assert box.read("data/app.db") == "live"
    assert box.steps()[-1] == "start ACC"
    assert not box.lock.exists()


def test_a_file_restore_fails_when_the_files_are_not_where_the_container_reads_them(
    tmp_path: Path,
) -> None:
    """The live file is there with the same name, so its size and time are compared."""
    box = _file_restore(tmp_path, "/data", DATA)
    box.write({"data/app.db": "live", "data/sub/a.txt": "live too"})
    done = box.run(CP_LANDS_ELSEWHERE="1")
    assert done.returncode != 0
    assert "is not the file of the snapshot" in done.stdout + done.stderr
    assert box.steps()[-1] == "start ACC"


# ── P3-19: Redis and its append-only file ────────────────────────────────────


def _redis(tmp_path: Path, **config: Any) -> Restore:
    box = Restore(tmp_path, "shop-redis", "/shop-redis.rdb", _tar({"dump.rdb": b"snapshot rdb"}))
    box.vars["accessories"] = {"shop-redis": {"image": "redis:7", "backup": True, **config}}
    box.write({"data/dump.rdb": "live rdb", "data/appendonlydir/live": "live aof"})
    return box


LIVE_REDIS = {"REDIS_SETTINGS": AOF_ON, "HELPER_KEYS": "10", "LIVE_KEYS": "10"}


def test_a_redis_without_aof_only_gets_the_rdb(tmp_path: Path) -> None:
    box = _redis(tmp_path)
    done = box.run(REDIS_SETTINGS=AOF_OFF)
    assert done.returncode == 0, done.stdout[-4000:] + done.stderr[-2000:]
    assert box.read("data/dump.rdb") == "snapshot rdb"
    assert box.steps() == [
        "restic snapshots",
        "ACC redis-cli PING",
        "ACC redis-cli <stdin",
        "backup pre-restore",
        "stop ACC",
        "restic dump",
        "cp - ACC:/data",
        "start ACC",
        "ACC redis-cli PING",
    ]


def test_a_redis_with_aof_gets_a_new_aof_from_the_restored_rdb(tmp_path: Path) -> None:
    box = _redis(tmp_path)
    done = box.run(**LIVE_REDIS)
    assert done.returncode == 0, done.stdout[-4000:] + done.stderr[-2000:]
    helper = "bay-restore-aof-ACC"
    steps = [s for s in box.steps() if not s.startswith("rm -f")]
    assert steps == [
        "restic snapshots",
        "ACC redis-cli PING",
        "ACC redis-cli <stdin",
        "backup pre-restore",
        "stop ACC",
        "restic dump",
        "cp - ACC:/data",
        "run helper script",
        "run one-shot server",
        f"{helper} redis-cli PING",
        f"{helper} redis-cli INFO keyspace",
        f"{helper} redis-cli CONFIG SET",
        f"{helper} redis-cli INFO persistence",
        f"stop -t 120 {helper}",
        "start ACC",
        "ACC redis-cli PING",
        "ACC redis-cli INFO keyspace",
    ]
    # The one-shot container is gone before the real one starts on the same files.
    assert box.steps()[box.steps().index("start ACC") - 1] == f"rm -f {helper}"
    [server] = [c["argv"] for c in box.calls() if c["argv"][:2] == ["run", "-d"]]
    text = " ".join(server)
    assert "--network none --volumes-from shop-redis sha256:feed redis-server" in text
    assert "--appendonly no" in text and "--databases 32" in text and "-v" not in server
    # The old AOF waits next to the new one.
    [aside] = [f for f in box.files() if ".pre-restore-" in f]
    assert aside.startswith("data/appendonlydir.pre-restore-") and box.read(aside) == "live aof"
    assert "data/appendonlydir/new" in box.files() and "data/appendonlydir/live" not in box.files()
    assert "The snapshot holds 10 keys" in done.stdout and ".pre-restore-" in done.stdout


def test_a_failed_aof_rebuild_puts_the_old_aof_back(tmp_path: Path) -> None:
    box = _redis(tmp_path)
    done = box.run(**LIVE_REDIS, REWRITE_FAILS="1")
    assert done.returncode != 0
    assert "could not write the append-only file" in done.stdout + done.stderr
    aof = {f: t for f, t in box.files().items() if "appendonly" in f}
    assert aof == {"data/appendonlydir/live": "live aof"}
    assert box.steps()[-2:] == ["rm -f bay-restore-aof-ACC", "start ACC"]
    assert not box.lock.exists()


def test_a_redis_that_did_not_load_the_keys_fails_the_restore(tmp_path: Path) -> None:
    box = _redis(tmp_path)
    done = box.run(**{**LIVE_REDIS, "LIVE_KEYS": "4"})
    assert done.returncode != 0
    assert "The snapshot holds 10 keys" in done.stdout and "has 4" in done.stdout


def test_a_redis_with_an_unknown_aof_setting_is_not_touched(tmp_path: Path) -> None:
    box = _redis(tmp_path)
    done = box.run()
    assert done.returncode != 0
    assert "Bay cannot read `appendonly`" in done.stdout
    # Refused before the paid safety backup and before the stop.
    assert box.steps() == ["restic snapshots", "ACC redis-cli PING", "ACC redis-cli <stdin"]
    # The operator can say it, for a container that cannot start.
    done = box.run(
        extra={"restore_redis_appendonly": "yes", "skip_pre_backup": True},
        HELPER_KEYS="10",
        LIVE_KEYS="10",
    )
    assert done.returncode == 0, done.stdout[-4000:]
    assert "run one-shot server" in box.steps()


def test_a_redis_with_a_password_is_restored_without_showing_it(tmp_path: Path) -> None:
    box = _redis(tmp_path, env={"secret": ["REDIS_PASSWORD"]})
    box.vars["secrets"] = {"SHOP_REDIS_REDIS_PASSWORD": HOSTILE}
    done = box.run(**LIVE_REDIS, SERVER_PASSWORD=HOSTILE)
    assert done.returncode == 0, done.stdout[-4000:] + done.stderr[-2000:]
    live = [c for c in box.calls() if c.get("container") == "shop-redis"]
    assert [c["env"].get("REDISCLI_AUTH") for c in live] == [None] + [HOSTILE] * 3
    assert HOSTILE not in json.dumps([c["argv"] for c in box.calls()])
    assert "$(id)" not in done.stdout + done.stderr


def test_a_redis_restore_dry_run_changes_nothing(tmp_path: Path) -> None:
    box = _redis(tmp_path)
    before = box.files()
    done = box.run("--check", **LIVE_REDIS)
    assert done.returncode == 0, done.stdout[-4000:] + done.stderr[-2000:]
    assert box.files() == before and box.steps() == []


# ── P3-21: MySQL ─────────────────────────────────────────────────────────────


def _mysql(tmp_path: Path, env: dict[str, Any], secrets: dict[str, str] | None = None) -> Restore:
    box = Restore(tmp_path, "shop-db", "/shop-db.sql", b"INSERT INTO notes VALUES (1);\n")
    box.vars["accessories"] = {"shop-db": {"image": "mysql:8", "backup": True, "env": env}}
    box.vars["secrets"] = secrets or {}
    return box


MYSQL_CASES: list[tuple[dict[str, Any], dict[str, str], str, str, str]] = [
    # env, vault, and the user, password and database that mysql must get
    (
        {
            "clear": {
                "MYSQL_ROOT_PASSWORD": HOSTILE,
                "MYSQL_USER": "app",
                "MYSQL_PASSWORD": "app-pw",
                "MYSQL_DATABASE": "my shop",
            }
        },
        {},
        "root",
        HOSTILE,
        "my shop",
    ),
    (
        {"clear": {"MYSQL_USER": "app"}, "secret": ["MYSQL_PASSWORD"]},
        {"SHOP_DB_MYSQL_PASSWORD": HOSTILE},
        "app",
        HOSTILE,
        "app",
    ),
    (
        {"secret": {"MYSQL_ROOT_PASSWORD": "SHARED_PW"}},
        {"SHARED_PW": "vault-pw"},
        "root",
        "vault-pw",
        "app",
    ),
]


def test_a_mysql_restore_logs_in_and_hides_the_password(tmp_path: Path) -> None:
    boxes = []
    for number, (env, secrets, *_) in enumerate(MYSQL_CASES):
        (tmp_path / str(number)).mkdir()
        boxes.append(_mysql(tmp_path / str(number), env, secrets))
    results = _run_together([(box, {"ANSIBLE_VERBOSITY": "1"}) for box in boxes])
    for case, box, (code, output) in zip(MYSQL_CASES, boxes, results, strict=True):
        _, _, user, password, database = case
        assert code == 0, output
        [call] = [c for c in box.calls() if c.get("cmd", [""])[0] == "mysql"]
        assert call["env"] == {"MYSQL_PWD": password}
        assert call["cmd"] == ["mysql", "-u", user, database]
        assert call["stdin"] == "INSERT INTO notes VALUES (1);\n"
        assert "MYSQL_PWD" in call["argv"] and password not in " ".join(call["argv"])
        assert password not in output and "$(id)" not in output


def test_a_failed_mysql_restore_reports_the_error_of_mysql(tmp_path: Path) -> None:
    """no_log hides the task result, so the next task says what went wrong."""
    box = _mysql(tmp_path, {"clear": {"MYSQL_ROOT_PASSWORD": "root-pw"}})
    done = box.run(MYSQL_FAILS="1")
    assert done.returncode != 0
    assert "Access denied for user" in done.stdout
    assert "root-pw" not in done.stdout + done.stderr


# ── P3-22: the lock ──────────────────────────────────────────────────────────


def _volume(tmp_path: Path, files: dict[str, bytes] | None = None) -> Restore:
    box = Restore(tmp_path, "bay_shop_data", "/bay_shop_data.tar", _tar(files or DATA))
    box.vars["volume_backups"] = {"shop_data": {"container": "shop", "path": "/app/data"}}
    box.env["RUNNING"] = "shop"
    return box


def _target(tmp_path: Path, method: str) -> Restore:
    if method == "mysql":
        return _mysql(tmp_path, {"clear": {"MYSQL_ROOT_PASSWORD": "root-pw"}})
    if method == "redis":
        box = _redis(tmp_path)
        box.env.update(LIVE_REDIS)
        return box
    return _file_restore(tmp_path, "/data", DATA) if method == "file" else _volume(tmp_path)


def test_every_live_restore_holds_the_lock(tmp_path: Path) -> None:
    cases = [(m, f) for m in ("mysql", "redis", "file", "volume") for f in (False, True)]
    boxes = []
    for method, fails in cases:
        folder = tmp_path / f"{method}-{fails}"
        folder.mkdir()
        boxes.append(_target(folder, method))
    results = _run_together(
        [
            (box, {"DUMP_FAILS": "1"} if fails else {})
            for box, (_, fails) in zip(boxes, cases, strict=True)
        ]
    )
    for (method, fails), box, (code, output) in zip(cases, boxes, results, strict=True):
        assert (code != 0) == fails, (method, output)
        calls = box.calls()
        # From the first stop to the last start (MySQL stops nothing: the dump).
        [dump] = [c for c in calls if c["argv"][0] == "dump"]
        lifecycle = [c for c in calls if c["argv"][0] in ("stop", "start")]
        assert dump["locked"], method
        assert all(c["locked"] for c in lifecycle), box.steps()
        assert bool(lifecycle) == (method != "mysql")
        assert box.lock.parent.is_dir() and not box.lock.exists(), (method, fails)


def test_a_scratch_restore_takes_no_lock() -> None:
    """The block of every other live method, and the one of Postgres, need `live`."""
    play = yaml.safe_load((ROOT / "restore.yml").read_text())[0]
    found = []

    def walk(tasks: list[dict[str, Any]], conditions: list[str]) -> None:
        for task in tasks:
            when = task.get("when", [])
            here = conditions + (when if isinstance(when, list) else [when])
            if task.get("name") == "Hold the restore lock":
                found.append(here)
            for key in ("block", "rescue", "always"):
                walk(task.get(key) or [], here)

    walk(play["tasks"], [])
    assert len(found) == 2
    assert all("_into == 'live'" in conditions for conditions in found)


# ── P3-23: SQLite side files of a volume ─────────────────────────────────────


def _aside(box: Restore) -> dict[str, str]:
    top = box.stack / "backup" / "restore-tmp"
    return {
        str(p.relative_to(top)).split("/", 1)[1]: p.read_text()
        for p in top.rglob("*")
        if p.is_file()
    }


def test_a_volume_restore_moves_newer_sqlite_side_files_aside(tmp_path: Path) -> None:
    box = _volume(
        tmp_path,
        {
            "data/": b"",
            "data/app.db": b"snapshot",
            "data/sub/": b"",
            "data/sub/b.db": b"snapshot b",
            "data/sub/b.db-wal": b"snapshot wal",
        },
    )
    box.write(
        {
            "data/app.db": "live",
            "data/app.db-wal": "live wal",
            "data/app.db-shm": "live shm",
            "data/sub/b.db": "live b",
            "data/sub/b.db-wal": "live b wal",
            "data/sub/b.db-journal": "live b journal",
            "data/other.txt": "kept",
            # Not in the archive: this database keeps its data, so also its -wal.
            "data/new.db": "new",
            "data/new.db-wal": "new wal",
            # Not SQLite at all.
            "data/trip-journal": "a text",
        }
    )
    done = box.run()
    assert done.returncode == 0, done.stdout[-4000:] + done.stderr[-2000:]
    assert box.files() == {
        "data/app.db": "snapshot",
        "data/sub/b.db": "snapshot b",
        "data/sub/b.db-wal": "snapshot wal",
        "data/other.txt": "kept",
        "data/new.db": "new",
        "data/new.db-wal": "new wal",
        "data/trip-journal": "a text",
    }
    # They are kept after the cleanup of the temp folder, and the play names them.
    assert _aside(box) == {
        "app.db-wal": "live wal",
        "app.db-shm": "live shm",
        "sub/b.db-wal": "live b wal",
        "sub/b.db-journal": "live b journal",
    }
    assert "app.db-wal" in done.stdout and "pre-restore-" in done.stdout


def test_a_failed_volume_restore_keeps_the_side_files_of_the_live_database(tmp_path: Path) -> None:
    """The -wal holds committed writes. Without it, the live database would lose them."""
    box = _volume(tmp_path)
    live = {"data/app.db": "live", "data/app.db-wal": "live wal", "data/sub/b.db-shm": "live shm"}
    box.write(live)
    done = box.run(DUMP_FAILS="1")
    assert done.returncode != 0
    assert box.files() == live and _aside(box) == {}
    assert box.steps()[-1] == "start shop"


def test_a_volume_without_side_files_leaves_no_temp_folder(tmp_path: Path) -> None:
    box = _volume(tmp_path)
    box.write({"data/app.db": "live"})
    done = box.run()
    assert done.returncode == 0, done.stdout[-4000:] + done.stderr[-2000:]
    assert box.read("data/app.db") == "snapshot"
    assert not (box.stack / "backup" / "restore-tmp").exists()


# ── real containers ──────────────────────────────────────────────────────────


def _docker(*args: str, stdin: bytes | None = None, check: bool = True) -> bytes:
    done = subprocess.run(["docker", *args], input=stdin, capture_output=True, timeout=600)
    assert not check or done.returncode == 0, done.stderr.decode()
    return done.stdout


@pytest.fixture
def container():
    """Starts containers with a volume at /data, and removes them after the test."""
    if (
        shutil.which("docker") is None
        or subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode != 0
    ):
        pytest.skip("no docker on this host")
    names = []

    def start(image: str, *command: str) -> str:
        name = f"bay-p3b-{uuid.uuid4().hex[:10]}"
        names.append(name)
        run = subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                name,
                "--stop-timeout",
                "1",
                "--network",
                "none",
                "-v",
                "/data",
                image,
                *command,
            ],
            capture_output=True,
            text=True,
            timeout=600,
        )
        if run.returncode != 0:
            pytest.skip(f"cannot start {image}: {run.stderr.strip()[:200]}")
        return name

    yield start
    for name in names:
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True, timeout=60)


def _real(box: Restore) -> Restore:
    """Use the docker of this host. The scripts folder keeps the fake restic."""
    (box.tmp / "bin" / "docker").unlink()
    return box


def test_a_real_file_restore(tmp_path: Path, container: Any) -> None:
    name = container(os.environ.get("BAY_TEST_ALPINE_IMAGE", "alpine:3"), "sleep", "600")
    _docker("exec", "-i", name, "tee", "/data/app.db", stdin=b"snapshot")
    box = Restore(tmp_path, name, f"/{name}.tar", _docker("cp", f"{name}:/data", "-"))
    box.vars["accessories"] = {name: {"image": "example/files:1", "backup": {"method": "file"}}}
    _docker("exec", "-i", name, "tee", "/data/app.db", stdin=b"live and newer")
    done = _real(box).run()
    assert done.returncode == 0, done.stdout[-4000:] + done.stderr[-2000:]
    assert _docker("exec", name, "cat", "/data/app.db") == b"snapshot"
    assert _docker("exec", name, "ls", "/data").split() == [b"app.db"]


@pytest.mark.parametrize(
    "options", [["--appendonly", "yes", "--requirepass", "s3 $cret"], ["--appendonly", "yes"], []]
)
@pytest.mark.parametrize(
    "image", os.environ.get("BAY_TEST_REDIS_IMAGES", "valkey/valkey:8-alpine").split(",")
)
def test_a_real_redis_restore_brings_the_snapshot_back(
    tmp_path: Path, container: Any, image: str, options: list[str]
) -> None:
    """Write A, take a backup, write B, restore, expect A."""
    command = ["valkey-server" if "valkey" in image else "redis-server", *options]
    name = container(image.strip(), *command)
    auth = ["-e", f"REDISCLI_AUTH={options[-1]}"] if "--requirepass" in options else []

    def cli(*args: str) -> str:
        return _docker("exec", *auth, name, "redis-cli", *args).decode().strip()

    def ready() -> None:
        for _ in range(100):
            if _docker("exec", *auth, name, "redis-cli", "PING", check=False).strip() == b"PONG":
                return
            time.sleep(0.1)
        pytest.fail("the server did not answer")

    ready()
    cli("SET", "a", "snapshot")
    cli("-n", "3", "SET", "other-db", "snapshot")
    cli("SAVE")
    box = Restore(tmp_path, name, f"/{name}.rdb", _docker("cp", f"{name}:/data/dump.rdb", "-"))
    box.vars["accessories"] = {name: {"image": "redis:7", "backup": True, "command": command}}
    cli("SET", "a", "live")
    cli("SET", "b", "live")
    done = _real(box).run()
    assert done.returncode == 0, done.stdout[-4000:] + done.stderr[-2000:]
    ready()
    assert cli("GET", "a") == "snapshot" and cli("-n", "3", "GET", "other-db") == "snapshot"
    assert cli("EXISTS", "b") == "0"
    # It holds after another restart, and new writes are kept.
    cli("SET", "c", "after")
    _docker("restart", name)
    ready()
    assert cli("GET", "a") == "snapshot"
    assert not options or cli("GET", "c") == "after"
    assert not _docker("ps", "-aq", "--filter", f"name=bay-restore-aof-{name}")
