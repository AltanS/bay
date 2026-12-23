"""Audit pair 2, slices E and G: gateway, backup and inventory commands.

P2-26b, P2-33 to P2-39 and P2-56b (gateway and backup), P2-42 to P2-46 and
P2-55c (inventory). Every remote call is faked: no Ansible, no network.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from bay_cli.commands import backup, gateway, region, server
from bay_cli.commands.gateway_backend import LocalHeadscaleBackend
from bay_cli.console import output as console_output
from bay_cli.context import Context
from bay_cli.errors import BayError
from bay_cli.inventory import HostEntry, InventoryConfig

cli = CliRunner()

SINGLE = "[production]\n192.0.2.1\n"
MULTI = "[eu:vars]\nansible_user=ops\n\n[eu]\n192.0.2.1\n\n[na]\n192.0.2.2\n\n[production:children]\neu\nna\n"

SHELL_NAMES = ["x; touch F", "x$(id)", "{{ lookup('pipe','id') }}", "x\nid", "x\n", "x'", "../x"]


@pytest.fixture(autouse=True)
def _reset_console_state():
    def reset() -> None:
        console_output.set_json_mode(False)
        console_output.set_yes_mode(False)
        console_output._message_buffer.clear()

    reset()
    yield
    reset()


@pytest.fixture
def fleet(tmp_path: Path) -> Context:
    root = tmp_path / "fleet"
    (root / "hosts").mkdir(parents=True)
    (root / "hosts" / "production").write_text(SINGLE)
    gv = root / "group_vars" / "all"
    gv.mkdir(parents=True)
    (gv / "main.yml").write_text("---\nstack_name: my-stack\ndomain_base: example.com\n")
    (gv / "access_gateway.yml").write_text("---\naccess_gateway: headscale\n")
    (gv / "services.yml").write_text(yaml.safe_dump({
        "accessories": {"postgres": {"image": "postgres:17", "backup": {"method": "pg_dump"}}},
        "volume_backups": {"Up.loads_1": {"container": "web", "path": "/data"}},
    }))
    return Context(fleet_root=root, framework_root=Path("/x/bay"), source="flag")


def _done(stdout: str = "", rc: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["ansible"], rc, stdout, "")


def _fake_host(monkeypatch, module, answer) -> list[dict[str, Any]]:
    """Replace the Ansible call of ``module``; ``answer`` maps a command to stdout."""
    calls: list[dict[str, Any]] = []

    def fake(env, cmd, **kwargs):
        calls.append({"env": env, "cmd": cmd, **kwargs})
        out = answer(cmd) if callable(answer) else answer
        return out if isinstance(out, subprocess.CompletedProcess) else _done(out)

    monkeypatch.setattr(module, "_run_on_host", fake)
    return calls


def _headscale(users: list[dict] = (), nodes: list[dict] = (), routes: list[dict] = ()):
    def answer(cmd: str) -> str:
        body: Any = ""
        if "users list" in cmd:
            body = json.dumps(list(users))
        elif "list-routes" in cmd:
            body = json.dumps(list(routes))
        elif "nodes list" in cmd:
            body = json.dumps(list(nodes))
        return f"192.0.2.1 | CHANGED | rc=0 >>\n{body}\n"

    return answer


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


# ── P2-26b: --region and --env of the gateway commands ──────────────────────


@pytest.mark.parametrize("inventory", [SINGLE, MULTI])
@pytest.mark.parametrize("args", [
    ["apikey", "expire", "abcdef"], ["add-user", "alice"], ["nodes"], ["status"], ["acl", "audit"],
])
def test_an_unknown_region_calls_no_host(fleet, monkeypatch, inventory, args) -> None:
    (fleet.fleet_root / "hosts" / "production").write_text(inventory)
    (fleet.group_vars / "all" / "acl.yml").write_text("---\nheadscale_acl_policy: {acls: []}\n")
    calls = _fake_host(monkeypatch, gateway, _headscale())
    out = cli.invoke(gateway.app, [*args, "--region", "typo"], obj=fleet)
    assert out.exit_code != 0
    assert "Unknown region 'typo'" in str(out.exception)
    assert calls == []


def test_the_region_comes_from_the_inventory_of_the_env(fleet) -> None:
    hosts = fleet.fleet_root / "hosts"
    (hosts / "production").write_text(MULTI)
    (hosts / "staging").write_text("[eu]\n198.51.100.7\n198.51.100.8\n\n[staging:children]\neu\n")
    # One host, not the group, and not the line of [eu:vars].
    assert gateway._get_control_host(fleet, "eu", "production") == "192.0.2.1"
    assert gateway._get_control_host(fleet, "eu", "staging") == "198.51.100.7"
    assert gateway._get_control_host(fleet, None, "staging") == "198.51.100.7"
    with pytest.raises(BayError, match="hosts/staging"):
        gateway._get_control_host(fleet, "na", "staging")
    # A group as env: the inventory that holds it.
    assert gateway._get_control_host(fleet, "na", "na") == "192.0.2.2"


# ── P2-33: no host matched ──────────────────────────────────────────────────


@pytest.mark.parametrize("args", [["apikey", "expire", "abcdef"], ["add-user", "alice"], ["nodes"]])
@pytest.mark.parametrize("stdout", [
    "", "[WARNING]: No hosts matched, nothing to do\n", "note: x | CHANGED | rc=0 >> in a text\n",
])
def test_a_command_that_ran_on_no_host_fails(fleet, monkeypatch, args, stdout) -> None:
    _fake_host(monkeypatch, gateway, stdout)
    out = cli.invoke(gateway.app, args, obj=fleet)
    assert out.exit_code != 0
    assert "expired" not in out.output and "created" not in out.output


def test_an_unknown_env_calls_no_host(fleet, monkeypatch) -> None:
    calls = _fake_host(monkeypatch, gateway, _headscale())
    out = cli.invoke(gateway.app, ["apikey", "expire", "abcdef", "--env", "prodution"], obj=fleet)
    assert out.exit_code != 0 and "Unknown environment 'prodution'" in str(out.exception)
    assert calls == []


def test_a_header_with_colors_counts_and_check_false_is_kept(monkeypatch) -> None:
    backend = LocalHeadscaleBackend("production", Path("/x"))
    _fake_host(monkeypatch, gateway, "\x1b[0;33mbox | CHANGED | rc=0 >>\x1b[0m\nhello\n")
    assert backend._exec("x") == "hello"
    _fake_host(monkeypatch, gateway, "box | FAILED | rc=1 >>\nno\n")
    assert backend._exec("x", check=False) == "no"


# ── P2-34 and P2-35: migrate-namespace ──────────────────────────────────────


@pytest.mark.parametrize(("name", "old", "new", "region_name", "expected"), [
    ("my-stack", "server", "my-stack", "", "my-stack"),
    ("my-stack-build-box", "server", "my-stack", "eu", "my-stack-build-box"),
    ("server", "server", "my-stack", "", "my-stack"),
    ("server", "server", "my-stack", "eu", "my-stack-eu"),
    ("server-build-box", "server", "my-stack", "eu", "my-stack-build-box"),
    ("shop", "server", "shop", "eu", "shop"),
    ("server-eu", "server", "shop", "", "shop-eu"),
    # The old name is a prefix of the new one.
    ("server-eu-box", "server", "server-eu", "", "server-eu-box"),
    ("server-na", "server", "server-eu", "", "server-eu-na"),
    # Not ours.
    ("phone", "server", "shop", "eu", None),
    ("servers", "server", "shop", "eu", None),
    ("alice-laptop", "server", "shop", "eu", None),
])
def test_only_the_old_prefix_of_a_node_name_changes(name, old, new, region_name, expected) -> None:
    assert gateway._namespaced_node_name(name, old, new, region_name) == expected


def _node(node_id: int, name: str, user: str = "server") -> dict:
    return {"id": node_id, "given_name": name, "user": {"id": 1, "name": user}}


def test_migrate_namespace_leaves_correct_and_foreign_nodes(fleet, monkeypatch) -> None:
    calls = _fake_host(monkeypatch, gateway, _headscale(
        users=[{"id": 1, "name": "server"}],
        nodes=[_node(1, "server-eu"), _node(2, "my-stack-build-box"), _node(3, "phone")],
    ))
    out = cli.invoke(gateway.app, ["migrate-namespace", "--yes"], obj=fleet)
    assert out.exit_code == 0, out.output
    renames = [c["cmd"] for c in calls if "nodes rename" in c["cmd"]]
    assert len(renames) == 1 and renames[0].endswith("--identifier 1 my-stack-eu")
    assert "'phone' not renamed" in out.output


@pytest.mark.parametrize("other", [_node(2, "my-stack"), _node(2, "my-stack", "alice"), _node(2, "server")])
def test_two_nodes_with_one_target_name_stop_before_the_first_change(fleet, monkeypatch, other) -> None:
    calls = _fake_host(monkeypatch, gateway, _headscale(
        users=[{"id": 1, "name": "server"}], nodes=[_node(1, "server"), other],
    ))
    out = cli.invoke(gateway.app, ["migrate-namespace", "--yes"], obj=fleet)
    assert out.exit_code == 1 and "Nothing was changed" in out.output
    assert not [c for c in calls if "rename" in c["cmd"]]


@pytest.mark.parametrize("flag", ["--to", "--from"])
@pytest.mark.parametrize("name", SHELL_NAMES)
def test_migrate_namespace_refuses_shell_text(fleet, monkeypatch, flag, name) -> None:
    calls = _fake_host(monkeypatch, gateway, _headscale())
    out = cli.invoke(gateway.app, ["migrate-namespace", "--yes", flag, name], obj=fleet)
    assert out.exit_code == 1
    assert calls == []


def test_a_bad_stack_name_is_named_as_the_source(fleet, monkeypatch) -> None:
    calls = _fake_host(monkeypatch, gateway, _headscale())
    fleet.main_vars_file.write_text("---\nstack_name: my.stack\n")
    out = cli.invoke(gateway.app, ["migrate-namespace", "--yes"], obj=fleet)
    assert out.exit_code == 1 and "stack_name" in out.output and "--to" in out.output
    assert calls == []


@pytest.mark.parametrize("name", SHELL_NAMES)
def test_the_backend_refuses_shell_text_too(monkeypatch, name) -> None:
    import typer

    calls = _fake_host(monkeypatch, gateway, _headscale(users=[{"id": 1, "name": name}]))
    backend = LocalHeadscaleBackend("production", Path("/x"))
    for call in (
        lambda: backend.create_user(name),
        lambda: backend.rename_user("server", name),
        lambda: backend.rename_user(name, "shop"),
    ):
        with pytest.raises(typer.Exit):
            call()
    assert calls == []


# ── P2-36: revoke the last route ────────────────────────────────────────────


@pytest.mark.parametrize(("approved", "tail"), [
    (["10.0.0.0/8"], "-r ''"),
    (["10.0.0.0/8", "192.168.0.0/24"], "-r 192.168.0.0/24"),
])
def test_revoke_always_sends_an_explicit_value(fleet, monkeypatch, approved, tail) -> None:
    calls = _fake_host(monkeypatch, gateway, _headscale(
        nodes=[_node(7, "box")], routes=[{"id": 7, "approved_routes": approved}],
    ))
    out = cli.invoke(gateway.app, ["route-approve", "box", "10.0.0.0/8", "--revoke"], obj=fleet)
    assert out.exit_code == 0, out.output
    assert calls[-1]["cmd"].endswith(f"approve-routes -i 7 {tail}")


# ── P2-56b: acl audit --json ────────────────────────────────────────────────


@pytest.mark.parametrize(("dst", "code"), [("192.0.2.99:*", 1), ("100.64.0.1:*", 0)])
def test_acl_audit_has_one_exit_code_in_both_modes(fleet, monkeypatch, dst, code) -> None:
    (fleet.group_vars / "all" / "acl.yml").write_text(yaml.safe_dump({
        "headscale_acl_policy": {"acls": [{"action": "accept", "src": ["*"], "dst": [dst]}]},
    }))
    node = {**_node(1, "box"), "ip_addresses": ["100.64.0.1"]}
    _fake_host(monkeypatch, gateway, _headscale(nodes=[node]))
    assert cli.invoke(gateway.app, ["acl", "audit"], obj=fleet).exit_code == code
    console_output.set_json_mode(True)
    out = cli.invoke(gateway.app, ["acl", "audit"], obj=fleet)
    assert out.exit_code == code
    assert json.loads(out.stdout)["data"]["unknown"] == (["box"] if code else [])


# ── P2-37: a backup that did not run ────────────────────────────────────────

ABSENT = "box-1 | SUCCESS | rc=0 >>\n\n"
PRESENT = f"box-1 | SUCCESS | rc=0 >>\n{backup._PRESENT_MARKER}\n"
DOWN = 'box-2 | UNREACHABLE! => {\n    "changed": false\n}\n'


@pytest.mark.parametrize("verb", ["run", "check"])
@pytest.mark.parametrize(("target", "probe", "text"), [
    ("postgres", _done(DOWN, 4), "box-2"),
    ("postgres", _done(PRESENT + DOWN, 4), "box-2"),
    ("postgres", _done("box-2 | FAILED | rc=2 >>\nx\n", 2), "box-2"),
    ("postgres", _done("", 0), "No host of 'production' answered"),
    ("postgres", _done("", 1), "No host of 'production' answered"),
    ("postgres", _done(ABSENT), "configured, but not installed"),
    ("postgrs", _done(ABSENT), "No such backup target 'postgrs'"),
])
def test_run_and_check_fail_when_nothing_ran(fleet, monkeypatch, verb, target, probe, text) -> None:
    calls = _fake_host(monkeypatch, backup, probe)
    out = cli.invoke(backup.app, [verb, target], obj=fleet)
    assert out.exit_code != 0
    assert text in str(out.exception)
    assert len(calls) == 1  # the probe only
    if target == "postgrs":
        assert "my-stack_Up.loads_1, postgres" in str(out.exception)


def test_restore_stops_when_a_host_is_down(fleet, monkeypatch) -> None:
    _fake_host(monkeypatch, backup, _done(PRESENT + DOWN, 4))
    monkeypatch.setattr(backup.ansible, "run_playbook", lambda *a, **k: pytest.fail("restore ran"))
    out = cli.invoke(backup.app, ["restore", "production", "postgres"], obj=fleet)
    assert out.exit_code != 0 and "box-2" in str(out.exception)


def test_run_all_with_no_backup_is_fine_but_not_for_an_unknown_env(fleet, monkeypatch) -> None:
    calls = _fake_host(monkeypatch, backup, "")
    assert cli.invoke(backup.app, ["run"], obj=fleet).exit_code == 0
    assert len(calls) == 1
    assert cli.invoke(backup.app, ["run", "--env", "prodution"], obj=fleet).exit_code != 0
    assert len(calls) == 1


# ── P2-38: target names ─────────────────────────────────────────────────────


@pytest.mark.parametrize("args", [
    ["list"], ["run"], ["check"], ["restore", "production"], ["restore-test", "production"],
])
@pytest.mark.parametrize("name", [*SHELL_NAMES, "x; id; true ", ""])
def test_backup_verbs_refuse_shell_text(fleet, monkeypatch, args, name) -> None:
    calls = _fake_host(monkeypatch, backup, PRESENT)
    monkeypatch.setattr(backup.ansible, "run_playbook", lambda *a, **k: pytest.fail("a play ran"))
    out = cli.invoke(backup.app, [*args, name], obj=fleet)
    assert out.exit_code != 0 and "Invalid backup target name" in str(out.exception)
    assert calls == []


def test_every_configured_name_passes(fleet) -> None:
    names = backup._configured_targets(fleet, "my-stack") | {"headscale"}
    assert "my-stack_Up.loads_1" in names
    for name in names:
        backup._check_target(name)


# ── P2-39: the restore menu ─────────────────────────────────────────────────


def _pick(monkeypatch, typed: list[str]) -> tuple[str, int]:
    """The chosen ID, and how many answers were read, from a list of 12 snapshots."""
    snaps = [{"short_id": f"{i:08x}", "time": f"2026-01-{i:02d}T00:00:00Z"} for i in range(1, 13)]
    _fake_host(monkeypatch, backup, f"box | CHANGED | rc=0 >>\n{json.dumps(snaps)}\n")
    answers = iter(typed)
    read: list[str] = []

    def prompt(*_a, **_k) -> str:
        read.append(next(answers))
        return read[-1]

    monkeypatch.setattr(backup.typer, "prompt", prompt)
    chosen = backup._pick_snapshot(
        "production", "postgres", "box", bay_dir=Path("/x"), stack="bay", snapshot=None
    )
    return chosen, len(read)


@pytest.mark.parametrize("bad", ["0", "-1", "11", "abc", "", "ab12cd3", "x; id", "²"])
def test_the_menu_asks_again(monkeypatch, bad) -> None:
    assert _pick(monkeypatch, [bad, "1"]) == ("0000000c", 2)


@pytest.mark.parametrize(("typed", "chosen"), [
    ("1", "0000000c"), (" 2 ", "0000000b"), ("10", "00000003"), ("latest", "latest"),
    ("12345678", "12345678"), ("ab" * 32, "ab" * 32),
])
def test_the_menu_takes_a_number_or_an_id(monkeypatch, typed, chosen) -> None:
    assert _pick(monkeypatch, [typed]) == (chosen, 1)


def test_the_menu_stops_at_the_end_of_the_input(fleet, monkeypatch) -> None:
    snaps = json.dumps([{"short_id": "ab12cd34", "time": "2026-01-01T00:00:00Z"}])
    _fake_host(monkeypatch, backup, lambda cmd: PRESENT if "test -f" in cmd
               else f"box-1 | CHANGED | rc=0 >>\n{snaps}\n")
    monkeypatch.setattr(backup.ansible, "run_playbook", lambda *a, **k: pytest.fail("restore ran"))
    out = cli.invoke(backup.app, ["restore", "production", "postgres"], input="0\n", obj=fleet)
    assert out.exit_code == 1


def test_the_snapshot_flag_takes_only_an_id(fleet, monkeypatch) -> None:
    calls = _fake_host(monkeypatch, backup, PRESENT)
    for verb in ("restore", "restore-test"):
        out = cli.invoke(
            backup.app, [verb, "production", "postgres", "--snapshot", "{{ x }}"], obj=fleet
        )
        assert out.exit_code != 0 and "Invalid snapshot ID" in str(out.exception)
    assert calls == []


# ── P2-42: an inventory round trip ──────────────────────────────────────────

QUOTED = (
    "# boxes\n"
    "[eu]\n"
    "main  ansible_host=192.0.2.1   ansible_ssh_common_args='-o ProxyJump=bastion' # keep\n"
    "tpl ansible_host=\"{{ lookup('env', 'BOX') }}\"\n"
    "; old\n"
    "\n"
    "[eu:vars]\n"
    "note = 'a b'\n"
    "[production:children]\n"
    "eu  # first\n"
)


def _load(path: Path, data: bytes) -> InventoryConfig:
    path.write_bytes(data)
    inv = InventoryConfig()
    inv.load(path)
    return inv


@pytest.mark.parametrize("text", [
    QUOTED, QUOTED.replace("\n", "\r\n"), QUOTED.rstrip("\n"), QUOTED + "\n\n",
    QUOTED.replace("\n", "\r\n", 3), "", "\n",
])
def test_a_save_without_a_change_keeps_every_byte(tmp_path, text) -> None:
    path = tmp_path / "production"
    inv = _load(path, text.encode())
    assert not inv.has_changes() and inv.diff() == ""
    inv.save()
    assert path.read_bytes() == text.encode()


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_a_removed_and_an_added_host_change_one_line_each(tmp_path, eol) -> None:
    path = tmp_path / "production"
    text = QUOTED.replace("\n", eol)
    inv = _load(path, text.encode())
    assert inv.remove_host("tpl")
    inv.save()
    lines = text.splitlines(keepends=True)
    assert path.read_bytes().decode().splitlines(keepends=True) == lines[:3] + lines[4:]

    inv.add_host("new", "192.0.2.9", "eu", {"ansible_ssh_common_args": "-o ProxyJump=b"})
    inv.save()
    got = path.read_bytes().decode().splitlines(keepends=True)
    assert got[3] == f"new ansible_ssh_common_args='-o ProxyJump=b' ansible_host=192.0.2.9{eol}"
    assert got[:3] + got[4:] == lines[:3] + lines[4:]


def test_the_parser_reads_comments_and_child_groups(tmp_path) -> None:
    inv = _load(tmp_path / "production", QUOTED.encode())
    assert [h["name"] for h in inv.list_hosts()] == ["main", "tpl"]
    assert inv.get_children_groups() == {"production": ["eu"]}
    assert HostEntry("a", {"x": "1 2"}).to_line() == "a x='1 2'"


# ── P2-43, P2-45, P2-46, P2-55c: server add ─────────────────────────────────


def _add(fleet, *args: str, json_mode=False, yes=False, **kwargs):
    console_output.set_json_mode(json_mode)
    console_output.set_yes_mode(yes)
    return cli.invoke(server.app, ["add", *args], obj=fleet, **kwargs)


@pytest.mark.parametrize(("inventory", "text"), [(SINGLE, "has no regions"), (MULTI, "bay region add")])
def test_an_unknown_region_changes_nothing(fleet, inventory, text) -> None:
    (fleet.fleet_root / "hosts" / "production").write_text(inventory)
    before = _snapshot_tree(fleet.fleet_root)
    out = _add(fleet, "192.0.2.9", "--region", "ap", yes=True)
    assert out.exit_code != 0
    assert text in f"{out.exception} {out.exception.hint}"
    assert _snapshot_tree(fleet.fleet_root) == before


def test_a_known_region_gets_the_server(fleet) -> None:
    path = fleet.fleet_root / "hosts" / "production"
    path.write_text(MULTI)
    out = _add(fleet, "192.0.2.9", "--region", "na", yes=True)
    assert out.exit_code == 0, out.output
    assert path.read_text() == MULTI.replace("192.0.2.2\n", "192.0.2.2\n192.0.2.9\n")
    assert "na.example.com" in (fleet.group_vars / "na" / "main.yml").read_text()


def test_a_flat_vars_file_of_the_region_is_not_hidden_by_a_stub(fleet) -> None:
    (fleet.fleet_root / "hosts" / "production").write_text(MULTI)
    (fleet.group_vars / "na.yml").write_text("---\ndomain_base: na.example.net\n")
    assert _add(fleet, "192.0.2.9", "--region", "na", yes=True).exit_code == 0
    assert not (fleet.group_vars / "na").exists()


def test_json_replaces_the_only_server_only_with_yes(fleet) -> None:
    path = fleet.fleet_root / "hosts" / "production"
    out = _add(fleet, "192.0.2.9", json_mode=True)
    assert out.exit_code != 0
    assert "192.0.2.1" in str(out.exception) and "--yes" in out.exception.hint
    assert path.read_text() == SINGLE

    out = _add(fleet, "192.0.2.9", "--dry-run", json_mode=True)
    assert out.exit_code == 0
    assert json.loads(out.stdout)["data"]["replaced"] == "192.0.2.1"
    assert path.read_text() == SINGLE

    out = _add(fleet, "192.0.2.9", json_mode=True, yes=True)
    assert out.exit_code == 0
    assert json.loads(out.stdout)["data"]["replaced"] == "192.0.2.1"
    assert path.read_text() == "[production]\n192.0.2.9\n"


def test_a_dry_run_writes_nothing_and_shows_brackets(fleet) -> None:
    (fleet.fleet_root / "hosts" / "production").write_text(MULTI)
    before = _snapshot_tree(fleet.fleet_root)
    out = _add(fleet, "192.0.2.9", "--region", "eu", "--dry-run")
    assert out.exit_code == 0, out.output
    assert "[eu]" in out.output and "+192.0.2.9" in out.output
    out = _add(fleet, "192.0.2.9", "--region", "eu", "--dry-run", json_mode=True)
    data = json.loads(out.stdout)["data"]
    assert data["created_group_vars"] is False and data["would_create_group_vars"] is True
    assert _snapshot_tree(fleet.fleet_root) == before
    assert not (fleet.group_vars / "eu").exists()


def test_a_remove_dry_run_shows_brackets(fleet) -> None:
    out = cli.invoke(server.app, ["remove", "192.0.2.1", "--dry-run"], obj=fleet)
    assert "[production]" in out.output


@pytest.mark.parametrize("address", [
    "not an ip # x", "192.0.2.9 a=b", "fe80::1%x ansible_connection=local", "192.0.2", "999.1.1.1",
    "192.0.2.9\n", "", "-x", "[eu]", "a/b", "192.0.2.0/24",
])
def test_a_bad_address_is_refused(fleet, address) -> None:
    before = _snapshot_tree(fleet.fleet_root)
    out = _add(fleet, "--", address, yes=True)
    assert out.exit_code != 0 and "Invalid server address" in str(out.exception)
    assert _snapshot_tree(fleet.fleet_root) == before


@pytest.mark.parametrize("address", ["192.0.2.9", "2001:db8::9", "box-1.example.com", "box1"])
def test_a_good_address_passes(address) -> None:
    server._check_address(address)


@pytest.mark.parametrize("name", ["../../x", "eu/x", "eu x", "eu\n", "EU"])
def test_a_bad_region_is_refused_before_a_question(fleet, name) -> None:
    out = _add(fleet, "192.0.2.9", "--region", name)
    assert out.exit_code != 0 and "Invalid region name" in str(out.exception)
    assert not (fleet.fleet_root.parent / "x").exists()


def test_inspect_still_finds_the_hosts_of_a_region(fleet, monkeypatch) -> None:
    (fleet.fleet_root / "hosts" / "production").write_text(MULTI)
    seen = []

    def detect(env, interface, *, bay_dir, limit=None):
        seen.append(limit)
        return {"mac": "", "address": "", "prefix_length": 24, "gateway": "", "dns_servers": []}

    monkeypatch.setattr(server, "_detect_network", detect)
    assert cli.invoke(server.app, ["inspect"], obj=fleet).exit_code == 0
    assert seen == ["192.0.2.1", "192.0.2.2"]


# ── P2-44: region add ───────────────────────────────────────────────────────


def _region_add(fleet, typed: str):
    # One command in the app: Typer runs it with no command name.
    return cli.invoke(region.app, [], input=typed, obj=fleet)


@pytest.mark.parametrize("name", ["all", "ungrouped", "production", "staging", "eu", "db"])
def test_a_reserved_region_name_is_refused(fleet, name) -> None:
    hosts = fleet.fleet_root / "hosts"
    (hosts / "production").write_text(MULTI + "\n[db]\n192.0.2.3\n")
    (hosts / "staging").write_text("[staging]\n192.0.2.4\n")
    before = _snapshot_tree(fleet.fleet_root)
    out = _region_add(fleet, f"{name}\n")
    assert out.exit_code != 0
    assert "Server IP" not in out.output
    assert _snapshot_tree(fleet.fleet_root) == before


@pytest.mark.parametrize("existing", ["ap/main.yml", "ap.yml"])
def test_existing_variables_of_a_region_are_kept(fleet, existing) -> None:
    (fleet.fleet_root / "hosts" / "production").write_text(MULTI)
    (fleet.group_vars / "all" / "access_gateway.yml").write_text(
        "---\naccess_gateway: headscale\nheadscale_domain: hs.example.com\n"
    )
    path = fleet.group_vars / existing
    path.parent.mkdir(exist_ok=True)
    path.write_text("---\nmine: true\n")
    before = _snapshot_tree(fleet.fleet_root)
    out = _region_add(fleet, "ap\n192.0.2.9\n")
    assert isinstance(out.exception, BayError) and "already exists" in str(out.exception)
    assert _snapshot_tree(fleet.fleet_root) == before


def test_the_region_file_is_never_replaced(fleet) -> None:
    path = fleet.group_vars / "ap" / "main.yml"
    path.parent.mkdir()
    path.write_text("mine\n")
    with pytest.raises(BayError, match="was not changed"):
        region._create_region_group_vars(fleet.fleet_root, "ap", "example.com")
    assert path.read_text() == "mine\n"


def test_a_new_region_with_other_files_in_its_folder_works(fleet) -> None:
    (fleet.fleet_root / "hosts" / "production").write_text(MULTI)
    (fleet.group_vars / "ap").mkdir()
    (fleet.group_vars / "ap" / "network.yml").write_text("---\n")
    out = _region_add(fleet, "ap\n192.0.2.9\n")
    assert out.exit_code == 0, out.output
    assert "ap.example.com" in (fleet.group_vars / "ap" / "main.yml").read_text()
    # The region that was just added now takes servers.
    assert _add(fleet, "192.0.2.10", "--region", "ap", yes=True).exit_code == 0
