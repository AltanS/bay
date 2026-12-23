"""Host security roles: crowdsec, crowdsec_allowlist, nftables, sshd_hardening, users.

Regressions pinned here (audit ids in brackets):

- [P3-06] ``meta: end_host`` in crowdsec_allowlist ended the whole play.
- [P3-07] one bad ``ip_blocklist`` entry left the box without a firewall at boot.
- [P3-08] ``crowdsec_trusted_ips`` was written to a key that no bouncer reads.
- [P3-09a] a lost nftables reload was never repeated.
- [P3-49b] ``masked: true`` cannot stop a timer that has a real unit file.
- [P3-50] a cloud image's sshd drop-in won over Bay's settings.
- [P3-51] ``keys: []`` and a removed user kept their SSH access.
- [P3-52] the cache-buster scenario banned ordinary app clients.

Most tests run the real role tasks with ansible-playbook. One play holds many
cases: each case is a host with its own variables and scratch folder, all on
this machine. The fake ``cscli`` answers as CrowdSec 1.7.6 and 1.8.2 do, also
where that is odd (exit code 0 for a value that it refuses).
"""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml
from helpers import make_ansible_env

ROOT = Path(__file__).resolve().parent.parent
ROLES = ROOT / "roles"
CROWDSEC = ROLES / "crowdsec"
NFTABLES = ROLES / "nftables"
SSHD = ROLES / "sshd_hardening"
USERS = ROLES / "users"
COLLECTIONS = ROOT / "vendor" / "collections"

_spec = importlib.util.spec_from_file_location(
    "crowdsec_filters_under_test", CROWDSEC / "filter_plugins" / "crowdsec_filters.py"
)
assert _spec is not None and _spec.loader is not None
filters = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(filters)

Task = dict[str, Any]


# ── Running role tasks, one host per case ───────────────────────────────────


def _load(path: Path) -> list[Task]:
    loaded = yaml.safe_load(path.read_text())
    assert isinstance(loaded, list)
    return loaded


def _flat(tasks: list[Task]) -> Iterator[Task]:
    for task in tasks:
        yield task
        for key in ("block", "rescue", "always"):
            yield from _flat(task.get(key) or [])


def _task(path: Path, name: str) -> Task:
    for task in _flat(_load(path)):
        if task.get("name") == name:
            return task
    raise AssertionError(f"task {name!r} not found in {path}")


def _index(path: Path, name: str) -> int:
    return [t.get("name") for t in _load(path)].index(name)


def _defaults(role: Path) -> dict[str, Any]:
    return yaml.safe_load((role / "defaults" / "main.yml").read_text())


def _local(task: Task) -> Task:
    """The task without root: no become, no owner and group."""
    task = {k: v for k, v in task.items() if k not in ("become", "become_user")}
    for key, args in task.items():
        if key.startswith("ansible.builtin.") and isinstance(args, dict):
            task[key] = {k: v for k, v in args.items() if k not in ("owner", "group")}
    return task


@dataclass
class Played:
    out: str
    recap: dict[str, dict[str, int]]

    def failed(self, host: str) -> bool:
        return self.recap[host]["failed"] > 0

    def fatal(self, host: str) -> str:
        """The failure lines of one host."""
        # A task with a loop prints "failed: [host] (item=...)" for each bad item.
        starts = (f"fatal: [{host}]: FAILED!", f"failed: [{host}] (item=")
        return " ".join(line for line in self.out.splitlines() if line.startswith(starts))


def _play(
    work: Path, hosts: dict[str, dict[str, Any]], *, check: bool = False, **play: Any
) -> Played:
    """Run one play over ``hosts``. PATH starts with the case's own ``bin``."""
    work.mkdir(parents=True, exist_ok=True)
    inventory = {}
    for host, variables in hosts.items():
        case_dir = work / host
        (case_dir / "bin").mkdir(parents=True, exist_ok=True)
        inventory[host] = {
            "ansible_connection": "local",
            "ansible_python_interpreter": sys.executable,
            "case_dir": str(case_dir),
            **variables,
        }
    (work / "hosts.json").write_text(json.dumps({"all": {"hosts": inventory}}))
    (work / "ansible.cfg").write_text("[defaults]\n")
    body = {
        "hosts": "all",
        "gather_facts": False,
        "environment": {"PATH": "{{ case_dir }}/bin:" + os.environ["PATH"]},
        **play,
    }
    (work / "play.yml").write_text(yaml.safe_dump([body], sort_keys=False))
    env = {
        **os.environ,
        "ANSIBLE_CONFIG": str(work / "ansible.cfg"),
        "ANSIBLE_NOCOLOR": "1",
        "ANSIBLE_FORCE_COLOR": "0",
        "ANSIBLE_FORKS": "8",
        "ANSIBLE_ROLES_PATH": str(ROLES),
        "ANSIBLE_COLLECTIONS_PATH": str(COLLECTIONS),
        "ANSIBLE_FILTER_PLUGINS": f"{ROOT / 'filter_plugins'}:{CROWDSEC / 'filter_plugins'}",
    }
    cmd = [
        sys.executable,
        "-m",
        "ansible.cli.playbook",
        "-i",
        str(work / "hosts.json"),
        *(["--check"] if check else []),
        str(work / "play.yml"),
    ]
    done = subprocess.run(cmd, cwd=work, env=env, capture_output=True, text=True, timeout=120)
    out = done.stdout + done.stderr
    recap = {
        m[1]: {k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", m[2])}
        for m in re.finditer(r"^(\S+)\s+: (ok=.*)$", out, re.M)
    }
    assert set(recap) == set(hosts), out[-3000:]
    assert "Conditionals must have a boolean result" not in out, out[-3000:]
    return Played(out, recap)


def _script(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


_CSCLI = f"""#!{sys.executable}
# A cscli with a state file. MODE: ok, old (no allowlists), down (no local API),
# deaf (accepts a value with exit code 0 and does not store it).
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
state, args = os.path.join(here, "allowlists.json"), sys.argv[1:]
mode = open(os.path.join(here, "mode")).read().strip()
with open(os.path.join(here, "calls"), "a") as log:
    log.write(" ".join(args) + "\\n")
def die(text, rc=1):
    print(text, file=sys.stderr); sys.exit(rc)
if args[:1] == ["version"]:
    print("version: v%s-debian-x" % ("1.4.6" if mode == "ancient" else "1.7.6")); sys.exit(0)
if mode == "old":
    die('level=fatal msg="unknown command \\\\"allowlists\\\\" for \\\\"cscli\\\\""')
if mode == "down":
    die("Error: connect: connection refused")
lists = json.load(open(state)) if os.path.exists(state) else {{}}
verb, name = args[1], args[2]
if verb == "create":
    if name in lists: die("Error: allowlist '%s' already exists" % name)
    lists[name] = []
elif name not in lists:
    die("Error: unable to get allowlist: API error: allowlist '%s' not found" % name)
elif verb == "inspect":
    print(json.dumps({{"name": name, "items": [{{"value": v}} for v in lists[name]]}}))
elif verb == "add" and mode != "deaf":
    lists[name].append(args[3])
elif verb == "remove":
    lists[name] = [v for v in lists[name] if v != args[3]]
json.dump(lists, open(state, "w"))
"""


def _cscli(case_dir: Path, mode: str = "ok", lists: dict[str, list[str]] | None = None) -> None:
    _script(case_dir / "bin" / "cscli", _CSCLI)
    (case_dir / "bin" / "mode").write_text(mode)
    if lists is not None:
        (case_dir / "bin" / "allowlists.json").write_text(json.dumps(lists))


def _lists(case_dir: Path) -> dict[str, list[str]]:
    path = case_dir / "bin" / "allowlists.json"
    return json.loads(path.read_text()) if path.exists() else {}


def _calls(case_dir: Path) -> list[str]:
    path = case_dir / "bin" / "calls"
    return path.read_text().splitlines() if path.exists() else []


# ── P3-06: the allowlist role skips itself, not the play ────────────────────


def _meta_actions(tasks: list[Task]) -> Iterator[str]:
    for task in _flat(tasks):
        action = task.get("ansible.builtin.meta", task.get("meta"))
        if action is not None:
            yield str(action)


def test_no_role_ends_the_play_of_a_host() -> None:
    """``end_host`` in a role skips every role after it, and the run is green.

    ``end_role`` needs ansible-core 2.18, and pyproject.toml allows 2.17.
    """
    found = [
        f"{path.relative_to(ROOT)}: meta: {action}"
        for path in sorted([*ROLES.glob("*/tasks/**/*.yml"), *ROLES.glob("*/handlers/**/*.yml")])
        for action in _meta_actions(yaml.safe_load(path.read_text()) or [])
        if action in {"end_host", "end_play", "end_batch", "end_role"}
    ]
    assert found == []


INVENTORY_LIST = (
    "argo-inventory"  # kept-argo: live CrowdSec allowlist name on hosts, migrate separately
)


@pytest.fixture(scope="module")
def allowlist_role(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Played]:
    work = tmp_path_factory.mktemp("p3_06")
    address = {"ansible_host": "203.0.113.11", "netplan_address": "203.0.113.12"}
    _cscli(work / "off")
    _cscli(work / "ancient", mode="ancient")
    _cscli(work / "ok", lists={INVENTORY_LIST: ["198.51.100.9"]})
    played = _play(
        work,
        {
            "off": {**address, "crowdsec_inventory_allowlist_enabled": False},
            "missing": address,
            "ancient": address,
            "ok": address,
        },
        roles=["crowdsec_allowlist"],
        post_tasks=[
            {
                "name": "marker",
                "ansible.builtin.copy": {
                    "content": "ran",
                    "dest": "{{ case_dir }}/marker",
                    "mode": "0600",
                },
            }
        ],
    )
    return work, played


@pytest.mark.skipif(shutil.which("cscli") is not None, reason="this machine has a real cscli")
@pytest.mark.parametrize("host", ["off", "missing", "ancient", "ok"])
def test_the_play_goes_on_after_the_allowlist_role(
    allowlist_role: tuple[Path, Played], host: str
) -> None:
    work, played = allowlist_role
    assert not played.failed(host), played.fatal(host)
    assert (work / host / "marker").exists()


def test_the_allowlist_role_still_syncs_and_still_skips(
    allowlist_role: tuple[Path, Played],
) -> None:
    work, _ = allowlist_role
    assert sorted(_lists(work / "ok")[INVENTORY_LIST]) == ["203.0.113.11", "203.0.113.12"]
    assert _calls(work / "off") == []
    assert _calls(work / "ancient") == ["version"]


# ── P3-07: ip_blocklist ─────────────────────────────────────────────────────

MIXED = ["192.0.2.1", "198.51.100.0/24", "2001:db8::1", "2001:db8:1::/48"]


def test_ip_entries_are_sorted_by_family_and_kind() -> None:
    assert filters.crowdsec_ip_entries(MIXED) == {
        "v4": ["192.0.2.1", "198.51.100.0/24"],
        "v6": ["2001:db8::1", "2001:db8:1::/48"],
        "addresses": ["192.0.2.1", "2001:db8::1"],
        "ranges": ["198.51.100.0/24", "2001:db8:1::/48"],
        "invalid": [],
    }


def test_ip_entries_are_canonical_and_unique() -> None:
    got = filters.crowdsec_ip_entries(
        ["192.0.2.5/24", "192.0.2.0/24", "2001:DB8::0001", "2001:db8::1"]
    )
    assert got["ranges"] == ["192.0.2.0/24"]
    assert got["addresses"] == ["2001:db8::1"]
    assert filters.crowdsec_ip_entries(None)["invalid"] == []


@pytest.mark.parametrize(
    "entry",
    [
        "192.0.2.999",
        "192.0.2.1/33",
        "192.0.2.0/255.255.255.0",
        "192.0.2.1 ",
        "",
        "example.com",
        "fe80::1%eth0",
        "2001:db8::/129",
        "192.0.2.1; drop",
        12345,
        None,
        {"ip": "192.0.2.1"},
    ],
)
def test_an_entry_that_is_no_ip_is_invalid(entry: Any) -> None:
    got = filters.crowdsec_ip_entries([entry, "192.0.2.1"])
    assert len(got["invalid"]) == 1
    assert got["v4"] == ["192.0.2.1"]


def test_conflicts_name_each_blocked_and_trusted_pair() -> None:
    blocked = ["198.51.100.0/24", "203.0.113.9", "2001:db8::/32"]
    assert filters.crowdsec_ip_conflicts(
        blocked, ["198.51.100.7", "203.0.113.0/24", "192.0.2.1"]
    ) == [
        "198.51.100.0/24 (blocked) and 198.51.100.7 (trusted)",
        "203.0.113.9 (blocked) and 203.0.113.0/24 (trusted)",
    ]
    assert filters.crowdsec_ip_conflicts(blocked, None) == []


def _blocklist(entries: list[Any]) -> str:
    env = make_ansible_env(CROWDSEC / "templates")
    env.filters["crowdsec_ip_entries"] = filters.crowdsec_ip_entries
    return env.get_template("nftables-blocklist.conf.j2").render(ip_blocklist=entries)


def _set_elements(conf: str, name: str) -> list[str]:
    body = conf.split(f"set {name} {{", 1)[1].split("\n  }\n", 1)[0]
    if "elements" not in body:
        return []
    return [e.strip() for e in body.split("elements = {", 1)[1].split("}", 1)[0].split(",")]


def test_the_blocklist_has_one_set_per_family() -> None:
    conf = _blocklist(MIXED)
    assert _set_elements(conf, "blocked_v4") == ["192.0.2.1", "198.51.100.0/24"]
    assert _set_elements(conf, "blocked_v6") == ["2001:db8::1", "2001:db8:1::/48"]
    assert "ip saddr @blocked_v4 drop" in conf
    assert "ip6 saddr @blocked_v6 drop" in conf


def _nft_available() -> bool:
    if shutil.which("nft") is None or shutil.which("unshare") is None:
        return False
    return (
        subprocess.run(["unshare", "-rn", "nft", "list", "ruleset"], capture_output=True).returncode
        == 0
    )


@pytest.mark.skipif(not _nft_available(), reason="needs nft and an unprivileged netns")
@pytest.mark.parametrize(
    "entries", [MIXED, MIXED[:1], MIXED[2:], ["192.0.2.5/24", "192.0.2.7"], []]
)
def test_nft_loads_the_blocklist_twice(tmp_path: Path, entries: list[str]) -> None:
    conf = tmp_path / "blocklist.conf"
    conf.write_text(_blocklist(entries))
    done = subprocess.run(
        ["unshare", "-rn", "sh", "-c", f"nft -c -f {conf} && nft -f {conf} && nft -f {conf}"],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize(
    ("tasks", "name"),
    [
        (CROWDSEC / "tasks" / "main.yml", "Deploy nftables blocklist configuration"),
        (NFTABLES / "tasks" / "main.yml", "Deploy nftables configuration"),
        (NFTABLES / "tasks" / "main.yml", "Deploy nftables pre-routing rules"),
    ],
)
def test_every_nftables_file_is_checked_before_it_is_written(tasks: Path, name: str) -> None:
    assert _task(tasks, name)["ansible.builtin.template"]["validate"] == "nft -c -f %s"


def test_the_cscli_import_covers_every_valid_entry() -> None:
    env = make_ansible_env(CROWDSEC / "templates")
    env.filters["crowdsec_ip_entries"] = filters.crowdsec_ip_entries
    seen = []
    for name in (
        "Import blocked single IPs as CrowdSec decisions",
        "Import blocked CIDR ranges as CrowdSec decisions",
    ):
        loop = _task(CROWDSEC / "tasks" / "main.yml", name)["loop"]
        seen.append(yaml.safe_load(env.from_string(loop).render(ip_blocklist=MIXED)))
    assert seen == [["192.0.2.1", "2001:db8::1"], ["198.51.100.0/24", "2001:db8:1::/48"]]


INPUT_CHECKS = [
    "Check the entries of ip_blocklist and crowdsec_trusted_ips",
    "Check that no address is blocked and trusted at the same time",
]


def test_bad_ip_lists_stop_the_role_before_any_change(tmp_path: Path) -> None:
    tasks = CROWDSEC / "tasks" / "main.yml"
    assert [t["name"] for t in _load(tasks)[:2]] == INPUT_CHECKS
    on = {"crowdsec_enabled": True}
    played = _play(
        tmp_path,
        {
            "good": {**on, "ip_blocklist": MIXED, "crowdsec_trusted_ips": ["203.0.113.20/32"]},
            "unset": on,
            "typo": {**on, "ip_blocklist": ["192.0.2.1", "192.0.2.999"]},
            "typo-trusted": {**on, "crowdsec_trusted_ips": ["vpn.example.com"]},
            "both": {
                **on,
                "ip_blocklist": ["203.0.113.0/24"],
                "crowdsec_trusted_ips": ["203.0.113.20"],
            },
            "off": {"crowdsec_enabled": False, "ip_blocklist": ["nonsense"]},
        },
        tasks=[_task(tasks, name) for name in INPUT_CHECKS],
    )
    assert {h for h in played.recap if played.failed(h)} == {"typo", "typo-trusted", "both"}
    assert "192.0.2.999" in played.fatal("typo")
    assert "ip_blocklist holds an entry" in played.fatal("typo")
    assert "crowdsec_trusted_ips holds an entry" in played.fatal("typo-trusted")
    assert "203.0.113.0/24 (blocked) and 203.0.113.20 (trusted)" in played.fatal("both")


# ── P3-08: crowdsec_trusted_ips ─────────────────────────────────────────────

TRUSTED = CROWDSEC / "tasks" / "trusted_ips.yml"
_EXCLUDE_TASK = "Remove the exclude_ips block that the bouncer never read"
_OLD_BLOCK = (
    "api_key: k\n"
    "# BEGIN ANSIBLE MANAGED - trusted IPs excluded from bouncer enforcement\n"
    "exclude_ips:\n  - 203.0.113.20\n"
    "# END ANSIBLE MANAGED - trusted IPs excluded from bouncer enforcement\n"
    "mode: nftables\n"
)


def _trusted_tasks() -> list[Task]:
    tasks = []
    for task in _load(TRUSTED):
        task = dict(task)
        if "retries" in task:
            task.update(retries=2, delay=0)
        if task["name"] == _EXCLUDE_TASK:
            task["ansible.builtin.blockinfile"] = {
                **task["ansible.builtin.blockinfile"],
                "path": "{{ case_dir }}/bouncer.yaml",
            }
            task.pop("notify")
        tasks.append(task)
    return tasks


# host: (cscli mode, lists before, crowdsec_trusted_ips, lists after, failure text)
_TRUSTED_CASES: dict[
    str, tuple[str, dict[str, list[str]], list[str], dict[str, list[str]], str]
] = {
    "create": (
        "ok",
        {},
        ["203.0.113.20/32", "2001:db8::/48"],
        {"bay-trusted": ["203.0.113.20/32", "2001:db8::/48"]},
        "",
    ),
    "same": (
        "ok",
        {"bay-trusted": ["203.0.113.20"]},
        ["203.0.113.20"],
        {"bay-trusted": ["203.0.113.20"]},
        "",
    ),
    "swap": (
        "ok",
        {"bay-trusted": ["203.0.113.20", "192.0.2.1"]},
        ["192.0.2.1", "198.51.100.0/24"],
        {"bay-trusted": ["192.0.2.1", "198.51.100.0/24"]},
        "",
    ),
    "emptied": (
        "ok",
        {"bay-trusted": ["203.0.113.20"], "other": ["192.0.2.9"]},
        [],
        {"bay-trusted": [], "other": ["192.0.2.9"]},
        "",
    ),
    "unused": ("ok", {}, [], {}, ""),
    "old": ("old", {}, ["203.0.113.20"], {}, "no `cscli allowlists` command"),
    "old-unused": ("old", {}, [], {}, ""),
    "down": ("down", {}, ["203.0.113.20"], {}, "connection refused"),
    "deaf": ("deaf", {}, ["203.0.113.20"], {"bay-trusted": []}, "Missing: 203.0.113.20"),
}


@pytest.fixture(scope="module")
def trusted_sync(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Played]:
    work = tmp_path_factory.mktemp("p3_08")
    hosts = {}
    for host, (mode, before, trusted, _after, _error) in _TRUSTED_CASES.items():
        _cscli(work / host, mode=mode, lists=before)
        (work / host / "bouncer.yaml").write_text(_OLD_BLOCK)
        hosts[host] = {**_defaults(CROWDSEC), "crowdsec_trusted_ips": trusted}
    return work, _play(work, hosts, tasks=_trusted_tasks())


@pytest.mark.parametrize("host", _TRUSTED_CASES)
def test_trusted_ips_are_synced_both_ways(trusted_sync: tuple[Path, Played], host: str) -> None:
    work, played = trusted_sync
    _mode, _before, _trusted, after, error = _TRUSTED_CASES[host]
    assert _lists(work / host) == after
    assert played.failed(host) is bool(error), played.fatal(host)
    assert error in played.fatal(host)


def test_an_unchanged_trusted_list_changes_nothing(trusted_sync: tuple[Path, Played]) -> None:
    work, _played = trusted_sync
    for host in ("same", "unused", "old-unused"):
        assert _calls(work / host) == ["allowlists inspect bay-trusted -o json"], host


def test_the_dead_exclude_ips_block_is_removed(trusted_sync: tuple[Path, Played]) -> None:
    work, _played = trusted_sync
    assert (work / "same" / "bouncer.yaml").read_text() == "api_key: k\nmode: nftables\n"
    # Nothing in the role writes the key again.
    writes = [
        t
        for path in CROWDSEC.glob("tasks/*.yml")
        for t in _flat(_load(path))
        if "exclude_ips:" in yaml.safe_dump(t)
    ]
    assert writes == []


def test_a_check_run_reports_and_writes_nothing(tmp_path: Path) -> None:
    _cscli(tmp_path / "box", lists={"bay-trusted": ["192.0.2.1"]})
    trusted = {**_defaults(CROWDSEC), "crowdsec_trusted_ips": ["203.0.113.20"]}
    tasks = [t for t in _trusted_tasks() if t["name"] != _EXCLUDE_TASK]
    played = _play(tmp_path, {"box": trusted, "new-box": trusted}, tasks=tasks, check=True)
    assert not played.failed("box") and not played.failed("new-box"), played.out[-3000:]
    assert _lists(tmp_path / "box") == {"bay-trusted": ["192.0.2.1"]}


def test_trusted_ips_are_synced_before_the_bouncer_starts() -> None:
    tasks = CROWDSEC / "tasks" / "main.yml"
    sync = _index(tasks, "Sync crowdsec_trusted_ips into a CrowdSec allowlist")
    assert _load(tasks)[sync]["ansible.builtin.import_tasks"] == "trusted_ips.yml"
    assert _index(tasks, "Ensure CrowdSec service is enabled and started") < sync
    assert sync < _index(tasks, "Ensure firewall bouncer service is enabled and started")
    assert sync < _index(tasks, "Import blocked single IPs as CrowdSec decisions")


# ── P3-09a: a lost nftables reload is repeated ──────────────────────────────

_NFT_ROLE_TASKS = [
    "Read live nftables ruleset fingerprint",
    "Deploy nftables configuration",
    "Re-read nftables ruleset fingerprint",
    "Read the fingerprint of the loaded ruleset",
    "Reload nftables only when the ruleset changed semantically",
    "Load the ruleset now, not at the end of the play",
    "Ensure the folder of the marker exists",
    "Record the fingerprint of the loaded ruleset",
]
_NFT_FAKE = """#!/bin/sh
here=$(dirname "$0")
[ "$1" = -c ] && exit 0
[ -e "$here/broken" ] && { echo "Error: load failed" >&2; exit 1; }
echo load >> "$here/loads"
"""


def _nft_loads(case_dir: Path) -> int:
    path = case_dir / "bin" / "loads"
    return len(path.read_text().splitlines()) if path.exists() else 0


def _nft_play(
    work: Path, hosts: list[str], extra: list[Task] | None = None, *, check: bool = False
) -> Played:
    variables = {
        **_defaults(NFTABLES),
        "nftables_config_path": "{{ case_dir }}/nftables.conf",
        "nftables_loaded_marker": "{{ case_dir }}/run/bay/nftables.loaded",
    }
    for host in hosts:
        _script(work / host / "bin" / "nft", _NFT_FAKE)
        template = work / host / "nftables.conf.j2"
        if not template.exists():
            template.write_text((NFTABLES / "templates" / "nftables.conf.j2").read_text())
    tasks = []
    for name in _NFT_ROLE_TASKS:
        task = _local(_task(NFTABLES / "tasks" / "main.yml", name))
        if "ansible.builtin.template" in task:
            task["ansible.builtin.template"]["src"] = "{{ case_dir }}/nftables.conf.j2"
        tasks.append(task)
    handlers = [_local(h) for h in _load(NFTABLES / "handlers" / "main.yml")]
    return _play(
        work,
        {h: variables for h in hosts},
        check=check,
        tasks=[*tasks, *(extra or [])],
        handlers=handlers,
    )


def test_the_ruleset_is_loaded_until_the_kernel_has_it(tmp_path: Path) -> None:
    hosts = ["same", "comment", "lost", "reboot", "hand-edit", "port"]
    marker = {h: tmp_path / h / "run" / "bay" / "nftables.loaded" for h in hosts}
    # The first run: no marker, one load, and a task after the role fails.
    first = _nft_play(
        tmp_path, hosts, extra=[{"name": "later role", "ansible.builtin.fail": {"msg": "boom"}}]
    )
    for host in hosts:
        assert "boom" in first.fatal(host)
        assert _nft_loads(tmp_path / host) == 1
        assert re.fullmatch(r"[0-9a-f]{64}\n", marker[host].read_text())

    (tmp_path / "comment" / "nftables.conf.j2").open("a").write("# only a comment\n")
    (tmp_path / "port" / "nftables.conf.j2").open("a").write("table inet extra {}\n")
    marker["lost"].write_text("0" * 64 + "\n")  # the file changed, the load never ran
    marker["reboot"].unlink()
    (tmp_path / "hand-edit" / "nftables.conf").open("a").write("table inet by_hand {}\n")
    before = marker["same"].read_text()

    second = _nft_play(tmp_path, hosts)
    assert not any(second.failed(h) for h in hosts), second.out[-3000:]
    assert {h: _nft_loads(tmp_path / h) - 1 for h in hosts} == {
        "same": 0,
        "comment": 0,
        "lost": 1,
        "reboot": 1,
        "hand-edit": 1,
        "port": 1,
    }
    # The comment still lands on the box, and the marker follows the ruleset.
    assert "# only a comment" in (tmp_path / "comment" / "nftables.conf").read_text()
    assert marker["comment"].read_text() == marker["lost"].read_text() == before
    assert marker["port"].read_text() != before


def test_a_failed_load_writes_no_marker_and_is_tried_again(tmp_path: Path) -> None:
    (tmp_path / "box" / "bin").mkdir(parents=True)
    broken = tmp_path / "box" / "bin" / "broken"
    marker = tmp_path / "box" / "run" / "bay" / "nftables.loaded"
    broken.touch()
    assert "load failed" in _nft_play(tmp_path, ["box"]).fatal("box")
    assert not marker.exists()
    broken.unlink()
    assert not _nft_play(tmp_path, ["box"]).failed("box")
    assert _nft_loads(tmp_path / "box") == 1
    assert marker.exists()


def test_a_check_run_without_a_marker_loads_and_writes_nothing(tmp_path: Path) -> None:
    """The state after a reboot: no /run/bay folder, which a check run does not create."""
    played = _nft_play(tmp_path, ["box"], check=True)
    assert not played.failed("box"), played.fatal("box")
    assert _nft_loads(tmp_path / "box") == 0
    assert not (tmp_path / "box" / "run").exists()


def test_the_load_runs_inside_the_role() -> None:
    names = [t.get("name") for t in _load(NFTABLES / "tasks" / "main.yml")]
    assert names[-3:] == _NFT_ROLE_TASKS[-3:]
    assert (
        _task(NFTABLES / "tasks" / "main.yml", names[-3])["ansible.builtin.meta"]
        == "flush_handlers"
    )
    assert _defaults(NFTABLES)["nftables_loaded_marker"].startswith("/run/")


# ── P3-49b: the data refresh timer stops ────────────────────────────────────


@pytest.mark.parametrize(
    "role", ["crowdsec", "crowdsec_allowlist", "nftables", "sshd_hardening", "users"]
)
def test_no_task_masks_a_unit_that_it_stops(role: str) -> None:
    for path in (ROLES / role / "tasks").glob("*.yml"):
        for task in _flat(_load(path)):
            args = (
                task.get("ansible.builtin.systemd")
                or task.get("ansible.builtin.systemd_service")
                or {}
            )
            assert not (args.get("state") == "stopped" and args.get("masked")), (
                f"{path.name}: {task['name']}"
            )


def test_the_refresh_timer_is_stopped_only_when_its_file_exists(tmp_path: Path) -> None:
    look = dict(_task(CROWDSEC / "tasks" / "main.yml", "Look for the CrowdSec data refresh timer"))
    look["ansible.builtin.stat"] = {"path": "{{ case_dir }}/timer"}
    stop = dict(
        _task(CROWDSEC / "tasks" / "main.yml", "Stop and disable CrowdSec data refresh timer")
    )
    args = stop.pop("ansible.builtin.systemd")
    assert (args["state"], args["enabled"]) == ("stopped", False)
    stop["ansible.builtin.copy"] = {
        "content": "x",
        "dest": "{{ case_dir }}/stopped",
        "mode": "0600",
    }
    for host in ("installed", "enabled", "masked", "never"):
        (tmp_path / host).mkdir()
    (tmp_path / "installed" / "timer").write_text("[Timer]\n")
    (tmp_path / "enabled" / "timer").write_text("[Timer]\n")
    (tmp_path / "masked" / "timer").symlink_to("/dev/null")
    off = {"crowdsec_enabled": True, "crowdsec_data_refresh_enabled": False}
    hosts = {
        "installed": off,
        "masked": off,
        "never": off,
        "enabled": {**off, "crowdsec_data_refresh_enabled": True},
    }
    played = _play(tmp_path, hosts, tasks=[look, stop])
    assert not any(played.failed(h) for h in hosts), played.out[-3000:]
    assert [h for h in hosts if (tmp_path / h / "stopped").exists()] == ["installed"]


# ── P3-50: Bay's sshd settings win ──────────────────────────────────────────

SSHD_TASKS = SSHD / "tasks" / "main.yml"


def _sshd_dropin(**variables: Any) -> str:
    env = make_ansible_env(SSHD / "templates")
    values = {
        key: env.from_string(value).render(**variables) if isinstance(value, str) else value
        for key, value in _defaults(SSHD).items()
    }
    return env.get_template("00-bay-hardening.conf.j2").render(**values)


def _settings(conf: str) -> list[str]:
    return [line for line in conf.splitlines() if line and not line.startswith("#")]


def test_the_sshd_dropin_follows_the_security_ssh_variables() -> None:
    assert _settings(_sshd_dropin()) == [
        "PasswordAuthentication no",
        "KbdInteractiveAuthentication no",
        "PermitRootLogin no",
    ]
    assert _settings(
        _sshd_dropin(
            security_ssh_password_authentication="yes",
            security_ssh_challenge_response_auth="yes",
            security_ssh_permit_root_login="prohibit-password",
        )
    ) == [
        "PasswordAuthentication yes",
        "KbdInteractiveAuthentication yes",
        "PermitRootLogin prohibit-password",
    ]


def test_the_sshd_dropins_are_checked_and_the_bay_file_sorts_first() -> None:
    dests = []
    for name in ("Deploy sshd access drop-in config", "Deploy sshd hardening drop-in config"):
        task = _task(SSHD_TASKS, name)
        assert task["ansible.builtin.template"]["validate"] == "sshd -t -f %s"
        assert task["notify"] == "Restart sshd"
        dests.append(Path(task["ansible.builtin.template"]["dest"]).name)
    assert sorted([*dests, "50-cloud-init.conf", "01-vendor.conf"])[0] == "00-bay-hardening.conf"


@pytest.mark.skipif(
    shutil.which("sshd") is None or shutil.which("ssh-keygen") is None, reason="needs sshd"
)
def test_real_sshd_uses_bay_over_a_cloud_image_dropin(tmp_path: Path) -> None:
    key, main, folder = tmp_path / "hostkey", tmp_path / "sshd_config", tmp_path / "sshd_config.d"
    folder.mkdir()
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    main.write_text(f"Include {folder}/*.conf\nPasswordAuthentication no\nPermitRootLogin no\n")
    (folder / "50-cloud-init.conf").write_text("PasswordAuthentication yes\nPermitRootLogin yes\n")

    def effective() -> set[str]:
        done = subprocess.run(
            ["sshd", "-T", "-f", str(main), "-h", str(key)], capture_output=True, text=True
        )
        assert done.returncode == 0, done.stderr
        return set(done.stdout.lower().splitlines())

    # The bug: the main file says no, and the drop-in wins.
    assert {"passwordauthentication yes", "permitrootlogin yes"} <= effective()
    (folder / "00-bay-hardening.conf").write_text(_sshd_dropin())
    assert {
        "passwordauthentication no",
        "kbdinteractiveauthentication no",
        "permitrootlogin no",
    } <= effective()


def _sshd_output(password: str = "no", root: str = "no", upper: bool = False) -> str:
    text = f"PermitRootLogin {root}\nPasswordAuthentication {password}\n"
    text += "KbdInteractiveAuthentication no\n"
    return text if upper else text.lower()


def test_the_run_fails_when_sshd_uses_another_value(tmp_path: Path) -> None:
    outputs = {
        "good": _sshd_output(),
        "new-sshd": _sshd_output(upper=True),
        "old-name": _sshd_output(root="without-password"),
        "overruled": _sshd_output(password="yes"),
    }
    for host, text in outputs.items():
        _script(tmp_path / host / "bin" / "sshd", f"#!/bin/sh\ncat <<'EOF'\n{text}EOF\n")
    hosts = {host: _defaults(SSHD) for host in outputs}
    hosts["old-name"] = {**hosts["old-name"], "security_ssh_permit_root_login": "prohibit-password"}
    played = _play(
        tmp_path,
        hosts,
        tasks=[
            _task(SSHD_TASKS, "Read the effective sshd configuration"),
            _task(SSHD_TASKS, "Check that the access settings are in effect"),
        ],
    )
    assert [h for h in hosts if played.failed(h)] == ["overruled"], played.out[-3000:]
    assert "passwordauthentication yes" in played.fatal("overruled")


def test_a_bad_sshd_config_is_never_restarted(tmp_path: Path) -> None:
    """The real handlers, with the restart replaced by a file."""
    handlers = _load(SSHD / "handlers" / "main.yml")
    restart = handlers[-1]
    assert restart["name"] == "Restart sshd"
    assert restart.pop("ansible.builtin.service") == {"name": "ssh", "state": "restarted"}
    restart["ansible.builtin.copy"] = {
        "content": "x",
        "dest": "{{ case_dir }}/restarted",
        "mode": "0600",
    }
    _script(tmp_path / "good" / "bin" / "sshd", "#!/bin/sh\nexit 0\n")
    _script(
        tmp_path / "bad" / "bin" / "sshd", "#!/bin/sh\necho 'line 1: Bad option' >&2; exit 255\n"
    )
    changed = {
        "name": "changed",
        "ansible.builtin.debug": {"msg": "x"},
        "changed_when": True,
        "notify": "Restart sshd",
    }
    played = _play(tmp_path, {"good": {}, "bad": {}}, tasks=[changed], handlers=handlers)
    assert (tmp_path / "good" / "restarted").exists()
    assert not (tmp_path / "bad" / "restarted").exists()
    assert "Bad option" in played.fatal("bad")


def test_sshd_restarts_inside_the_role_and_is_checked_after() -> None:
    names = [t["name"] for t in _load(SSHD_TASKS)]
    flush = names.index("Restart sshd now if its configuration changed")
    assert _load(SSHD_TASKS)[flush]["ansible.builtin.meta"] == "flush_handlers"
    assert (
        names.index("Deploy sshd hardening drop-in config")
        < flush
        < names.index("Read the effective sshd configuration")
    )


# ── P3-51: keys and removed users ───────────────────────────────────────────

USERS_TASKS = USERS / "tasks" / "main.yml"


def _public_key(fill: bytes, comment: str) -> str:
    """A well-formed ed25519 key line. Built here, so no key text is in the repository."""
    blob = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + fill * 32
    return f"ssh-ed25519 {base64.b64encode(blob).decode()} {comment}"


_KEY_A = _public_key(b"a", "a@example")
_KEY_B = _public_key(b"b", "b@example")
_USER_CHECKS = ["Check the key list of each user", "Check the names in users_removed"]


def test_the_user_checks_run_before_any_change() -> None:
    assert [t["name"] for t in _load(USERS_TASKS)[:2]] == _USER_CHECKS
    assert _defaults(USERS)["users_removed"] == []


def _user(name: str, **extra: Any) -> dict[str, Any]:
    return {"name": name, "groups": ["ssh-access"], **extra}


# host: (extra variables, text of the refusal, "" when it is allowed)
_BASE = [_user("bay-admin", keys=[_KEY_A]), _user("bay", keys=[])]
_USER_CASES: dict[str, tuple[dict[str, Any], str]] = {
    # The scaffold and the example give the app user `keys: []` (no SSH login).
    "scaffold": ({"users": _BASE}, ""),
    "hand-managed": ({"users": [_user("bay-admin"), _user("bay")]}, ""),
    "revoked": ({"users": [*_BASE, _user("jdoe", keys=[])]}, ""),
    "removed": ({"users": _BASE, "users_removed": ["jdoe"]}, ""),
    "admin-empty": ({"users": [_user("bay-admin", keys=[])]}, "the `keys` of bay-admin"),
    "connecting-empty": (
        {"users": [*_BASE, _user("deployer", keys=[])], "ansible_user": "deployer"},
        "the `keys` of deployer",
    ),
    "null": ({"users": [*_BASE, _user("jdoe", keys=None)]}, "the `keys` of jdoe"),
    "text": ({"users": [*_BASE, _user("jdoe", keys=_KEY_B)]}, "the `keys` of jdoe"),
    "blank": ({"users": [*_BASE, _user("jdoe", keys=[" "])]}, "the `keys` of jdoe"),
    "remove-admin": (
        {"users": _BASE, "users_removed": ["jdoe", "bay-admin"]},
        'does not remove \\"bay-admin\\"',
    ),
    "remove-app": ({"users": [], "users_removed": ["bay"]}, 'does not remove \\"bay\\"'),
    "remove-root": ({"users": _BASE, "users_removed": ["root"]}, 'does not remove \\"root\\"'),
    "remove-connecting": (
        {"users": _BASE, "users_removed": ["deployer"], "ansible_user": "deployer"},
        'does not remove \\"deployer\\"',
    ),
    "remove-listed": (
        {"users": [*_BASE, _user("jdoe")], "users_removed": ["jdoe"]},
        'does not remove \\"jdoe\\"',
    ),
}


@pytest.fixture(scope="module")
def user_checks(tmp_path_factory: pytest.TempPathFactory) -> Played:
    names = {"admin_user": "bay-admin", "app_user": "bay", "ansible_user": "bay-admin"}
    hosts = {host: {**names, **extra} for host, (extra, _) in _USER_CASES.items()}
    return _play(
        tmp_path_factory.mktemp("p3_51"), hosts, tasks=[_task(USERS_TASKS, n) for n in _USER_CHECKS]
    )


@pytest.mark.parametrize("host", _USER_CASES)
def test_a_lockout_is_refused(user_checks: Played, host: str) -> None:
    refusal = _USER_CASES[host][1]
    assert user_checks.failed(host) is bool(refusal), user_checks.fatal(host)
    assert refusal in user_checks.fatal(host)


@pytest.mark.skipif(
    not (COLLECTIONS / "ansible_collections" / "ansible" / "posix").is_dir(),
    reason="needs the vendored ansible.posix collection",
)
def test_only_a_defined_key_list_changes_the_key_file(tmp_path: Path) -> None:
    """``[a]`` sets the keys, ``[]`` removes all, no ``keys`` touches nothing."""
    me = subprocess.run(["id", "-un"], capture_output=True, text=True, check=True).stdout.strip()
    tasks = []
    for name in (
        "Deploy SSH authorized keys",
        "Remove all SSH keys of a user with an empty key list",
    ):
        task = _local(_task(USERS_TASKS, name))
        task["ansible.posix.authorized_key"] = {
            **task["ansible.posix.authorized_key"],
            "user": me,
            "path": "{{ case_dir }}/authorized_keys",
            "manage_dir": False,
        }
        tasks.append(task)
    cases = {"set": {"keys": [_KEY_A]}, "emptied": {"keys": []}, "by-hand": {}}
    for host in cases:
        (tmp_path / host).mkdir()
        (tmp_path / host / "authorized_keys").write_text(f"{_KEY_B}\n")
    hosts = {host: {"users": [_user("someone", **extra)]} for host, extra in cases.items()}
    played = _play(tmp_path, hosts, tasks=tasks)
    assert not any(played.failed(h) for h in hosts), played.out[-3000:]
    keys = {h: (tmp_path / h / "authorized_keys").read_text().split("\n")[:-1] for h in hosts}
    assert keys == {"set": [_KEY_A], "emptied": [], "by-hand": [_KEY_B]}
    # A second run finds nothing to do.
    assert all(r["changed"] == 0 for r in _play(tmp_path, hosts, tasks=tasks).recap.values())


def test_a_removed_user_loses_the_account_and_the_sudo_rule() -> None:
    account = _task(USERS_TASKS, "Remove former user accounts")
    assert account["ansible.builtin.user"] == {"name": "{{ item }}", "state": "absent"}
    rule = _task(USERS_TASKS, "Remove the sudo rule of former user accounts")
    assert rule["ansible.builtin.file"] == {"path": "/etc/sudoers.d/{{ item }}", "state": "absent"}
    assert account["loop"] == rule["loop"] == "{{ users_removed | default([], true) }}"


# ── P3-52: the cache-buster scenario is opt-in ──────────────────────────────


def _runs(task: Task, item: dict[str, Any]) -> bool:
    env = make_ansible_env(CROWDSEC / "templates")
    values = {"crowdsec_enabled": True, "item": item}
    results = [env.from_string("{{ " + str(c) + " }}").render(values) for c in task["when"]]
    return all(result == "True" for result in results)


def test_the_cache_buster_scenario_is_off_and_removed_by_default() -> None:
    defaults = _defaults(CROWDSEC)
    assert defaults["crowdsec_scenario_cache_buster_probe"] is False
    item = {
        "template": "cache-buster-probe",
        "enabled": defaults["crowdsec_scenario_cache_buster_probe"],
    }
    tasks = CROWDSEC / "tasks" / "main.yml"
    assert not _runs(_task(tasks, "Deploy built-in scenarios"), item)
    assert _runs(_task(tasks, "Remove disabled built-in scenarios"), item)
    profiles = make_ansible_env(CROWDSEC / "templates").get_template("profiles.yaml.j2")
    assert "cache_buster_probe" not in profiles.render(**defaults)
    assert "cache_buster_probe" in profiles.render(
        **{**defaults, "crowdsec_scenario_cache_buster_probe": True}
    )


def test_the_opt_in_scenario_counts_each_query_string_once() -> None:
    template = make_ansible_env(CROWDSEC / "templates").get_template(
        "scenarios/cache-buster-probe.yaml.j2"
    )
    scenario = yaml.safe_load(template.render(**_defaults(CROWDSEC)))
    assert scenario["distinct"] == "evt.Meta.http_args"
    assert scenario["groupby"] == "evt.Meta.source_ip"
