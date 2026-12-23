"""Regression tests of the CLI audit: webhooks, context, import, vault, alerts, self, output.

P2-47 to P2-56. No test reaches GitHub, a host or a real vault.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any

import pytest
import requests
import typer
import yaml
from helpers import typer_ctx
from typer.testing import CliRunner

from bay_cli import ansible, context, fleetsync, importer, lockfile, roundtrip
from bay_cli import runner as bay_runner
from bay_cli.cli import app
from bay_cli.commands import alerts, secret, self_cmd, vault
from bay_cli.console import output
from bay_cli.context import Context, fleet_dir_for_name
from bay_cli.errors import BayError, FleetSelectionError
from bay_cli.fleet import GENERATED_SERVICES
from bay_cli.github_webhook import fleet_hook_targets, parse_repo_owner_name

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_add_webhook import FakeGitHub, bay_hook  # noqa: E402
from test_import import _small_fleet, _svc, lock, toml  # noqa: E402
from test_self_and_fleet import checkout, home  # noqa: E402, F401
from test_webhook_probe import ORPHAN, _git, _prune_hooks, fleet  # noqa: E402, F401

cli = CliRunner()


def _text(result: Any) -> str:
    return result.output + str(result.exception or "")


def _deletes(fake: FakeGitHub) -> list[dict]:
    return [c for c in fake.calls if c["method"] == "DELETE"]


def _prune(root: Path, monkeypatch: pytest.MonkeyPatch, *args: str, hooks: Any = None, **fail: Any):
    fake = FakeGitHub(_prune_hooks() if hooks is None else hooks)
    fake.fail.update(fail.get("fail") or {})
    monkeypatch.setattr(requests, "request", fake.request)
    root_args = [a for a in args if a in ("--yes", "--json")]
    rest = [a for a in args if a not in root_args]
    result = cli.invoke(
        app, ["--fleet", str(root), *root_args, "service", "prune-webhooks", "acme/shop", *rest]
    )
    return result, fake


# ── P2-47: prune-webhooks ─────────────────────────────────────────────────


def _repin(root: Path, name: str, **changes: Any) -> None:
    path = lockfile.lock_path(root, name)
    raw = lockfile.read(path)
    assert raw is not None
    raw.update(changes)
    lockfile.write(path, raw)


@pytest.mark.parametrize("where", ["env", "project"])
def test_prune_stops_when_a_pinned_commit_cannot_be_read(fleet, monkeypatch, where):  # noqa: F811
    gone = "d" * 40
    if where == "env":
        _repin(fleet, "shop", envs={"production": {"box": "eu-1", "commit": gone}})
    else:
        _repin(fleet, "shop", commit=gone, envs={})
    result, fake = _prune(fleet, monkeypatch, "--yes")
    assert result.exit_code != 0
    assert f"cannot read commit {gone[:12]}" in _text(result) and "shop" in _text(result)
    assert fake.calls == []


def test_a_project_with_no_pin_is_no_problem_and_keeps_its_hook(fleet, monkeypatch):  # noqa: F811
    """No pin: the env never deployed. Its container in services.yml can have a live hook."""
    _repin(fleet, "shop", commit=None, envs={})
    hooks, problems = fleet_hook_targets(Context.for_fleet_root(fleet))
    assert problems == [] and "shop" not in {h.project for h in hooks}
    result, fake = _prune(fleet, monkeypatch, "--yes")
    assert result.exit_code == 0, _text(result)
    assert [c["url"].rsplit("/", 1)[1] for c in _deletes(fake)] == ["30"]


@pytest.mark.parametrize("state", ["edited", "missing"])
def test_prune_stops_when_services_yml_is_not_what_bay_compiled(
    fleet, monkeypatch, state  # noqa: F811
):
    from bay_cli import plan

    if state == "missing":
        (fleet / GENERATED_SERVICES).unlink()
    else:
        monkeypatch.setattr(plan, "current_services", lambda cx: ({"services": {}}, "edited"))
    result, fake = _prune(fleet, monkeypatch, "--yes")
    assert result.exit_code != 0 and "services.yml" in _text(result)
    assert fake.calls == []


def _with_remote(root: Path, tmp_path: Path) -> Path:
    """Give the fleet a remote that holds its HEAD; return a second clone of it."""
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "locks")
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(root), str(bare)], check=True)
    _git(root, "remote", "add", "origin", str(bare))
    _git(root, "fetch", "-q")
    branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
    _git(root, "branch", "-q", "-u", f"origin/{branch}")
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True)
    return other


def _advance(other: Path) -> None:
    (other / "note.txt").write_text("from another machine\n")
    _git(other, "add", "-A")
    _git(other, "commit", "-q", "-m", "other machine")
    _git(other, "push", "-q")


def test_prune_refuses_a_fleet_that_is_not_in_step(fleet, tmp_path, monkeypatch):  # noqa: F811
    other = _with_remote(fleet, tmp_path)
    result, fake = _prune(fleet, monkeypatch, "--dry-run")
    assert result.exit_code == 0 and "may be wrong" not in _text(result)

    _advance(other)
    result, fake = _prune(fleet, monkeypatch, "--yes")  # behind
    assert result.exit_code == 1 and "1 commit(s) behind" in _text(result)
    assert not _deletes(fake)
    result, fake = _prune(fleet, monkeypatch, "--dry-run")  # the list stays available
    assert result.exit_code == 0 and "may be wrong" in _text(result) and "30" in result.output

    _git(fleet, "commit", "-q", "--allow-empty", "-m", "local")  # diverged
    result, fake = _prune(fleet, monkeypatch, "--yes")
    assert result.exit_code == 1 and "diverged" in _text(result) and not _deletes(fake)

    _git(fleet, "remote", "set-url", "origin", str(tmp_path / "gone.git"))  # unreachable
    result, fake = _prune(fleet, monkeypatch, "--yes")
    assert result.exit_code == 1 and "cannot fetch" in _text(result) and not _deletes(fake)


def test_prune_deletes_in_a_fleet_that_is_in_step(fleet, tmp_path, monkeypatch):  # noqa: F811
    _with_remote(fleet, tmp_path)
    result, fake = _prune(fleet, monkeypatch, "--yes")
    assert result.exit_code == 0, _text(result)
    assert len(_deletes(fake)) == 1


def test_a_refused_delete_exits_1(fleet, monkeypatch):  # noqa: F811
    result, _ = _prune(fleet, monkeypatch, "--yes", "--json",
                       hooks=[bay_hook(30, ORPHAN)], fail={("DELETE", "/hooks/30"): 500})
    assert result.exit_code == 1
    doc = json.loads(result.stdout)
    assert doc["ok"] is False and doc["data"]["failed"] == [30] and doc["data"]["deleted"] == []


# ── P2-48: repo names ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("url", "want"),
    [
        ("https://github.com/acme/example.com", ("acme", "example.com")),
        ("https://github.com/acme/example.com.git", ("acme", "example.com")),
        ("https://github.com/acme/site.git/", ("acme", "site")),
        ("https://github.com/acme/.github", ("acme", ".github")),
        ("https://user:tok-placeholder@github.com/acme/shop.git", ("acme", "shop")),
        ("git@github.com:acme/example.com.git", ("acme", "example.com")),
        ("ssh://git@github.com/acme/example.com.git", ("acme", "example.com")),
        ("ssh://git@github.com:22/acme/shop", ("acme", "shop")),
        ("ssh://ssh.github.com:443/acme/shop.git", ("acme", "shop")),
        ("https://github.com/acme/shop/tree/main", None),
        ("https://github.com/acme/shop?x=1", None),
        ("https://github.com/acme/..", None),
        ("https://github.com/acme", None),
        ("https://github.com.evil.example/acme/shop", None),
        ("https://evil.example/@github.com/acme/shop", None),
        ("ssh://git@gitlab.example/acme/shop", None),
    ],
)
def test_parse_repo_owner_name(url: str, want: tuple[str, str] | None) -> None:
    assert parse_repo_owner_name(url) == want


# ── P2-49: the fleet name ─────────────────────────────────────────────────


@pytest.mark.parametrize("name", ["/tmp/x", "../x", "a/b", "", "acme\n", ".", "..", "Acme", "-a"])
def test_a_path_is_not_a_fleet_name(name: str) -> None:
    with pytest.raises(FleetSelectionError, match="is not a fleet name") as err:
        fleet_dir_for_name(name)
    assert err.value.reason == context.REASON_FLEET_NAME


def test_a_normal_fleet_name_works() -> None:
    for name in ("acme", "acme-2", "0lab"):
        (context.fleets_root() / name).mkdir(parents=True, exist_ok=True)
        assert fleet_dir_for_name(name).name == name


def test_bay_toml_and_the_variable_cannot_select_a_folder(tmp_path, monkeypatch) -> None:
    evil = tmp_path / "evil"
    evil.mkdir()
    (evil / "bay.fleet.toml").write_text('name = "evil"\n')
    repo = tmp_path / "app"
    repo.mkdir()
    (repo / "bay.toml").write_text(f'name = "app"\nfleet = "{evil}"\n')
    monkeypatch.chdir(repo)
    with pytest.raises(FleetSelectionError) as err:
        Context.resolve()
    assert str(repo / "bay.toml") in str(err.value) and str(evil) in str(err.value)
    (repo / "bay.toml").unlink()
    monkeypatch.setenv("BAY_FLEET_NAME", str(evil))
    with pytest.raises(FleetSelectionError, match="BAY_FLEET_NAME"):
        Context.resolve()


# ── P2-50: import volume keys ─────────────────────────────────────────────


def _import(tmp_path: Path, services: dict[str, Any]) -> tuple[importer.ImportResult, Path, Path]:
    legacy = _small_fleet(tmp_path / "legacy", "[production]\n192.0.2.40\n", services,
                          ["production"])
    result = importer.import_fleet(legacy, "small")
    out = tmp_path / "fleet"
    result.write(out)
    return result, out, legacy


def _shop(*worker_volumes: str) -> dict[str, Any]:
    worker = _svc(3001, volumes=list(worker_volumes))
    # The main container reads the URL of the worker: the import makes it [services.worker].
    env = {"env": {"clear": {"WORKER_URL": "http://shop-worker:3001"}}}
    return {
        "shop": _svc(3000, **env, volumes=["shop_data:/data"]),
        "shop-worker": worker,
    }


def _volume_flags(result: importer.ImportResult) -> list[str]:
    return [f for f in result.flags if "volume key" in f]


def test_two_volumes_never_share_one_key(tmp_path: Path) -> None:
    result, out, legacy = _import(tmp_path, _shop("shop_worker_data:/data"))
    doc = toml(out, "projects/shop/bay.toml")
    assert doc["mounts"][0]["volume"] == "data"
    assert doc["services"]["worker"]["mounts"][0]["volume"] == "shop_worker_data"
    assert lock(out, "shop")["envs"]["production"]["adopted"]["volumes"] == {
        "data": "shop_data", "shop_worker_data": "shop_worker_data"}
    (flag,) = _volume_flags(result)
    assert "shop_data" in flag and "shop_worker_data" in flag
    gate = roundtrip.run_gate(legacy, name="small", workdir=tmp_path / "gate")
    assert gate.ok, "\n".join(gate.summary_lines())


def test_a_volume_shared_on_purpose_is_one_key_with_no_flag(tmp_path: Path) -> None:
    result, out, _ = _import(tmp_path, _shop("shop_data:/data"))
    services = toml(out, "projects/shop/bay.toml")["services"]
    assert services["worker"]["mounts"][0]["volume"] == "data"
    assert lock(out, "shop")["envs"]["production"]["adopted"]["volumes"] == {"data": "shop_data"}
    assert _volume_flags(result) == []


def test_a_clash_in_one_container_gets_a_number(tmp_path: Path) -> None:
    app_ = _svc(3000, volumes=["app_data:/a", "data:/b", "Data:/c"])
    result, out, _ = _import(tmp_path, {"app": app_})
    keys = [m["volume"] for m in toml(out, "projects/app/bay.toml")["mounts"]]
    assert keys == ["data", "data-2", "data-3"]
    assert lock(out, "app")["envs"]["production"]["adopted"]["volumes"] == {
        "data": "app_data", "data-2": "data", "data-3": "Data"}
    assert len(_volume_flags(result)) == 2


# ── P2-51: secret --hash ──────────────────────────────────────────────────

PASSWORD = "pa'ss-placeholder "  # the last space is part of it


@pytest.mark.parametrize("module,call", [("argon2", secret._hash_argon2),  # kept-argo: argon2 lib name, substring match only, not a rename
                                         ("bcrypt", secret._hash_bcrypt)])
def test_the_password_is_on_stdin_only(monkeypatch, capsys, module, call) -> None:
    seen: list[tuple[list[str], dict]] = []

    def fail(cmd, **kwargs):
        seen.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 1, "", "uv: no network")

    monkeypatch.setitem(sys.modules, module, None)  # the import fails: the fallback runs
    monkeypatch.setattr(bay_runner.subprocess, "run", fail)
    with pytest.raises(BayError) as err:
        call(PASSWORD)
    ((cmd, kwargs),) = seen
    assert kwargs["input"] == PASSWORD
    shown = " ".join(cmd) + str(err.value) + "".join(capsys.readouterr())
    assert "placeholder" not in shown


@pytest.mark.parametrize("capture", [True, False])
def test_the_runner_passes_the_input(capture: bool, tmp_path: Path) -> None:
    out = tmp_path / "got"
    code = f"import sys; open({str(out)!r}, 'w').write(sys.stdin.read())"
    # The stream mode hands over real files, so give it some (pytest replaces them).
    with open(os.devnull, "w") as null, pytest.MonkeyPatch.context() as mp:
        mp.setattr(sys, "stdout", null)
        mp.setattr(sys, "stderr", null)
        bay_runner.run([sys.executable, "-c", code], capture=capture, input=PASSWORD)
    assert out.read_text() == PASSWORD


# ── P2-52: vault set ──────────────────────────────────────────────────────

VAULT = """\
---
# keep: who owns this vault
secrets:
  # keep: the shop
  OLD: yes-it-is
  FLAG: yes
"""


@pytest.fixture
def vault_fleet(tmp_path: Path):
    root = tmp_path / "vfleet"
    (root / "group_vars" / "production").mkdir(parents=True)
    (root / "group_vars" / "production" / "secrets.yml").write_text(VAULT)
    yield root
    ansible.bind_fleet(None)


def _plain_vault(action: str, vault_file: str, *, output: str | None = None, **_: Any) -> None:
    """ansible-vault without the encryption."""
    if output is not None:
        Path(output).write_text(Path(vault_file).read_text())


def _set(root: Path, key: str, value: str) -> str:
    vault.set_key(typer_ctx(Context.for_fleet_root(root)), "production", key, value)
    return (root / "group_vars" / "production" / "secrets.yml").read_text()


_PARALLEL = """\
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[3])
from helpers import typer_ctx
from bay_cli import ansible
from bay_cli.commands import vault
from bay_cli.context import Context

def slow(action, vault_file, *, output=None, **_):
    text = Path(vault_file).read_text()
    time.sleep(0.15)
    Path(output).write_text(text)

ansible.vault_cmd = slow
vault.set_key(typer_ctx(Context.for_fleet_root(Path(sys.argv[1]))), "production", sys.argv[2], "v")
"""


@pytest.mark.parametrize("git", [True, False])
def test_parallel_sets_keep_every_key(vault_fleet: Path, tmp_path: Path, git: bool) -> None:
    if git:
        _git(vault_fleet, "init", "-q")
        _git(vault_fleet, "add", "-A")
        _git(vault_fleet, "commit", "-q", "-m", "fleet")
    script = tmp_path / "one_set.py"
    script.write_text(_PARALLEL)
    runs = [
        subprocess.Popen([sys.executable, str(script), str(vault_fleet), f"KEY_{i}",
                          str(Path(__file__).parent)],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for i in range(4)
    ]
    for run in runs:
        out, _ = run.communicate(timeout=60)
        assert run.returncode == 0, out
    folder = vault_fleet / "group_vars" / "production"
    got = yaml.safe_load((folder / "secrets.yml").read_text())["secrets"]
    assert {f"KEY_{i}" for i in range(4)} <= set(got) and got["OLD"] == "yes-it-is"
    assert [p.name for p in folder.iterdir()] == ["secrets.yml"]  # no temp or lock file


def test_a_set_keeps_comments_and_other_values(vault_fleet: Path, monkeypatch) -> None:
    monkeypatch.setattr(ansible, "vault_cmd", _plain_vault)
    text = _set(vault_fleet, "NEW", "yes")
    assert "# keep: who owns this vault" in text and "# keep: the shop" in text
    assert text.startswith("---\n")
    # Read as Ansible reads it: the new value is text, the old boolean stays one.
    assert yaml.safe_load(text)["secrets"] == {"OLD": "yes-it-is", "FLAG": True, "NEW": "yes"}


@pytest.mark.parametrize("value", ["012", "null", "1:30", "a: b # c", "", " x ",
                                   "-----BEGIN X-----\nab\n\ncd\n-----END X-----\n", "é\t\\"])
def test_a_value_is_always_the_same_text(value: str) -> None:
    for before in ("secrets:\n", "# note\n", "", "a: 1\n", "secrets: {}\n", VAULT):
        after = vault._with_secret(before, "production", "NO", value)
        assert yaml.safe_load(after)["secrets"]["NO"] == value
        assert ("# note" in after) == ("# note" in before)


def test_a_yaml_error_shows_no_value(vault_fleet: Path, monkeypatch, capsys) -> None:
    path = vault_fleet / "group_vars" / "production" / "secrets.yml"
    bad = "secrets:\n  A: b\n  TOKEN: 'hidden-placeholder\n"
    path.write_text(bad)
    monkeypatch.setattr(ansible, "vault_cmd", _plain_vault)
    with pytest.raises(BayError, match="not valid YAML at line") as err:
        _set(vault_fleet, "NEW", "x")
    assert "hidden" not in str(err.value) + str(err.value.hint) + "".join(capsys.readouterr())
    assert err.value.__suppress_context__ and path.read_text() == bad


def test_a_failed_encrypt_leaves_the_old_vault(vault_fleet: Path, monkeypatch) -> None:
    def broken(action: str, vault_file: str, *, output: str | None = None, **_: Any) -> None:
        _plain_vault(action, vault_file, output=output)
        if action == "encrypt":
            Path(str(output)).write_text("half")
            raise BayError("stopped")

    monkeypatch.setattr(ansible, "vault_cmd", broken)
    with pytest.raises(BayError, match="stopped"):
        _set(vault_fleet, "NEW", "x")
    folder = vault_fleet / "group_vars" / "production"
    assert (folder / "secrets.yml").read_text() == VAULT
    assert [p.name for p in folder.iterdir()] == ["secrets.yml"]


def test_a_set_waits_only_so_long_for_another_run(vault_fleet: Path, monkeypatch) -> None:
    def busy(*_a: Any, **_k: Any) -> Any:
        raise fleetsync.SyncError("busy", reason=fleetsync.REASON_BUSY,
                                  exit_code=fleetsync.EXIT_BUSY)

    monkeypatch.setattr(fleetsync, "run_lock", busy)
    monkeypatch.setattr(vault, "LOCK_WAIT_SECONDS", 0.2)
    with pytest.raises(fleetsync.SyncError) as err:
        _set(vault_fleet, "NEW", "x")
    assert err.value.exit_code == fleetsync.EXIT_BUSY


@pytest.mark.parametrize("case", ["alone", "newer vault", "busy"])
def test_an_edit_is_written_or_kept(vault_fleet: Path, monkeypatch, case: str) -> None:
    """It never overwrites a newer vault, and an edit that is not written is not lost."""
    folder = vault_fleet / "group_vars" / "production"
    path = folder / "secrets.yml"

    def editor(action: str, vault_file: str, **_: Any) -> None:
        Path(vault_file).write_text("secrets: {EDITED: a}\n")
        if case == "newer vault":
            path.write_text("secrets: {FROM_SET: b}\n")

    def busy(*_a: Any, **_k: Any) -> Any:
        raise fleetsync.SyncError("busy", reason=fleetsync.REASON_BUSY)

    monkeypatch.setattr(ansible, "vault_cmd", editor)
    if case == "busy":
        monkeypatch.setattr(fleetsync, "run_lock", busy)
        monkeypatch.setattr(vault, "LOCK_WAIT_SECONDS", 0.0)
    result = cli.invoke(app, ["--fleet", str(vault_fleet), "vault", "edit", "production"])
    if case == "alone":
        assert result.exit_code == 0, _text(result)
        assert "EDITED" in path.read_text() and list(folder.iterdir()) == [path]
        return
    assert result.exit_code != 0 and "Your edit is kept" in _text(result)
    assert "EDITED" not in path.read_text()
    (left,) = [p for p in folder.iterdir() if p != path]
    assert "EDITED" in left.read_text()


# ── P2-53: timed mutes ────────────────────────────────────────────────────


@pytest.fixture
def acx(tmp_path: Path) -> Context:
    (tmp_path / "group_vars" / "all").mkdir(parents=True)
    return Context.for_fleet_root(tmp_path)


def _mute(cx: Context, pattern: str, for_: str | None = None) -> dict[str, Any]:
    alerts.disable_alert(typer_ctx(cx), pattern=pattern, for_=for_, permanent=for_ is None)
    return alerts._load_config(cx)


def _rows(cx: Context, capsys) -> dict[str, dict[str, Any]]:
    capsys.readouterr()
    alerts.list_alerts(typer_ctx(cx), recipient=None, level=None, as_json=True)
    return {r["id"]: r for r in json.loads(capsys.readouterr().out)["alerts"]}


def _doctor(cx: Context, capsys) -> tuple[int, str]:
    capsys.readouterr()
    code = 0
    try:
        alerts.doctor(typer_ctx(cx))
    except typer.Exit as exc:
        code = exc.exit_code
    return code, " ".join(capsys.readouterr().out.split())


def test_a_timed_mute_ends_and_list_and_doctor_agree(acx, capsys, monkeypatch) -> None:
    alerts._save_config(acx, {"alert_recipients": [
        {"name": "chat", "adapter": "webhook", "min_level": "debug",
         "config": {"url": "https://c.example.com"}}]})
    config = _mute(acx, "host.disk_warn", "2h")
    assert "alerts_disabled" not in config and config["alert_policy_mute"] == ["host.disk_warn"]
    row = _rows(acx, capsys)["host.disk_warn"]
    assert (row["state"], row["mute"]) == ("muted", "timed")
    assert row["muted_until"] == config["alert_policy_mute_until"]
    code, out = _doctor(acx, capsys)
    assert code == 0 and "1 timed mute(s), expiring in" in out

    later = time.time() + 3 * 3600
    monkeypatch.setattr(alerts.time, "time", lambda: later)
    row = _rows(acx, capsys)["host.disk_warn"]
    assert (row["state"], row["mute"], row["muted_until"]) == ("delivered", None, None)
    code, out = _doctor(acx, capsys)
    assert code == 0 and "inert" in out


def test_a_permanent_mute_stays_permanent_after_a_timed_one(acx, capsys) -> None:
    _mute(acx, "host.disk_page")
    config = _mute(acx, "host.disk_warn", "1h")
    assert config["alerts_disabled"] == ["host.disk_page"]
    assert config["alert_policy_mute"] == ["host.disk_warn"]
    rows = _rows(acx, capsys)
    assert rows["host.disk_page"]["mute"] == "permanent"
    code, out = _doctor(acx, capsys)
    assert code == 1 and "PERMANENT mute(s) with no expiry: host.disk_page" in out


def test_the_shared_expiry(acx, capsys, monkeypatch) -> None:
    first = _mute(acx, "host.disk_warn", "7d")["alert_policy_mute_until"]
    capsys.readouterr()
    config = _mute(acx, "host.disk_page", "1h")  # the later time stays, and Bay says so
    assert config["alert_policy_mute_until"] == first
    assert "share one expiry" in capsys.readouterr().out
    # After the window, a new one does not revive the old IDs.
    later = time.time() + 8 * 86400
    monkeypatch.setattr(alerts.time, "time", lambda: later)
    config = _mute(acx, "host.disk_recovered", "1h")
    assert config["alert_policy_mute"] == ["host.disk_recovered"]
    assert config["alert_policy_mute_until"] == int(later) + 3600
    # An enabled ID leaves no window behind for the next one.
    alerts.enable_alert(typer_ctx(acx), pattern="host.disk_recovered")
    assert alerts._load_config(acx)["alert_policy_mute_until"] == 0


def test_doctor_names_a_mute_that_an_older_bay_wrote_twice(acx, capsys) -> None:
    alerts._save_config(acx, {"alerts_disabled": ["host.disk_warn"],
                              "alert_policy_mute": ["host.disk_warn"],
                              "alert_policy_mute_until": int(time.time()) - 60})
    code, out = _doctor(acx, capsys)
    assert code == 1 and "bay alerts enable host.disk_warn" in out
    alerts.enable_alert(typer_ctx(acx), pattern="host.disk_warn")
    assert _doctor(acx, capsys)[0] == 0


def test_the_control_node_alerts_are_the_ones_the_playbooks_send(acx, capsys) -> None:
    """send_alert.yml does not read the timed mutes, so Bay must not call them muted."""
    root = Path(__file__).resolve().parent.parent
    files = [*root.glob("*.yml"), *(root / "roles").rglob("*.yml")]
    sent = {m for f in files
            for m in re.findall(r"^\s+_bay_alert_id: ([a-z_]+\.[a-z_]+)$", f.read_text(), re.M)}
    assert sent == alerts._CONTROL_NODE_IDS
    _mute(acx, "deploy.failed", "1h")
    assert "does not stop deploy.failed" in " ".join(capsys.readouterr().out.split())
    assert _rows(acx, capsys)["deploy.failed"]["mute"] is None


def test_an_encrypted_alerts_file_is_never_overwritten(acx) -> None:
    path = alerts._config_path(acx)
    path.write_text("$ANSIBLE_VAULT;1.1;AES256\n6162\n")
    with pytest.raises(BayError, match="is encrypted"):
        _mute(acx, "host.disk_warn", "1h")
    assert path.read_text().startswith("$ANSIBLE_VAULT")


# ── P2-54: self update ────────────────────────────────────────────────────


def test_a_failed_self_update_can_be_run_again(checkout, monkeypatch) -> None:  # noqa: F811
    root, steps = checkout
    calls: list[int] = []

    def sync(_root: Path) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise BayError("uv sync failed")

    monkeypatch.setattr(self_cmd.ansible, "sync_deps", sync)
    first = cli.invoke(app, ["self", "update"])
    assert first.exit_code == 1 and _git(root, "describe", "--tags") == "v1.1.0" and steps == []
    second = cli.invoke(app, ["self", "update"])
    assert second.exit_code == 0, _text(second)
    assert len(calls) == 2 and steps == ["install framework"]
    assert "Already at v1.1.0, dependencies checked" in second.output


# ── P2-55: foreign text is not markup ─────────────────────────────────────

FOREIGN_TEXT = "ERROR [/opt/bay/x] on [eu] :warning: [bold]b[/bold]"


def test_child_output_is_printed_as_it_is(capsys) -> None:
    code = f"import sys; sys.stderr.write({FOREIGN_TEXT!r}); sys.exit(3)"
    with pytest.raises(BayError, match="Command failed"):
        bay_runner.run([sys.executable, "-c", code], message="Doing [/x]")
    out = " ".join(capsys.readouterr().out.split())
    assert FOREIGN_TEXT in out and "Doing [/x]" in out


@pytest.mark.parametrize("name", ["info", "success", "warning", "error", "header"])
def test_a_message_is_printed_as_it_is(name: str, capsys) -> None:
    getattr(output, name)(FOREIGN_TEXT)
    assert FOREIGN_TEXT in " ".join(capsys.readouterr().out.split())


def test_the_json_buffer_gets_the_raw_text() -> None:
    output.set_json_mode(True)
    output.warning(FOREIGN_TEXT)
    assert output.drain_messages() == [f"! {FOREIGN_TEXT}"]


def test_service_show_prints_the_yaml_as_it_is(fleet) -> None:  # noqa: F811
    (fleet / GENERATED_SERVICES).write_text(
        yaml.safe_dump({"services": {"shop": {"image": "x", "command": FOREIGN_TEXT}}}, width=999)
    )
    result = cli.invoke(app, ["--fleet", str(fleet), "service", "show", "shop"])
    assert result.exit_code == 0, _text(result)
    assert FOREIGN_TEXT in " ".join(result.output.split())


# ── P2-56: one JSON document ──────────────────────────────────────────────


def test_emit_result_can_say_not_ok(capsys) -> None:
    output.set_json_mode(True)
    output.emit_result({"a": 1}, command="x", ok=False)
    output.emit_result({"a": 1})
    text = capsys.readouterr().out
    first, end = json.JSONDecoder().raw_decode(text)
    assert first["ok"] is False and json.loads(text[end:])["ok"] is True


@pytest.mark.parametrize("capture", [True, False])
def test_child_output_never_reaches_stdout_in_json_mode(capture: bool, tmp_path: Path) -> None:
    """Both modes, in a real process: the stream mode hands over the file descriptors."""
    code = textwrap.dedent(f"""\
        import sys
        from bay_cli import console, runner
        console.set_json_mode(True)
        child = [sys.executable, "-c", "print('child says hi'); raise SystemExit(2)"]
        runner.run(child, message="Working", capture={capture}, check=False)
        console.emit_result({{"done": 1}})
    """)
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert json.loads(done.stdout)["data"] == {"done": 1}
    assert "child says hi" in done.stderr


@pytest.mark.parametrize("verb", ["pull", "push"])
@pytest.mark.parametrize("work", [False, True])
def test_fleet_sync_verbs_print_one_document(
    fleet, tmp_path, verb: str, work: bool  # noqa: F811
) -> None:
    other = _with_remote(fleet, tmp_path)
    if work and verb == "pull":
        _advance(other)
    elif work:
        _git(fleet, "commit", "-q", "--allow-empty", "-m", "local")
    head = _git(fleet, "rev-parse", "HEAD")
    result = cli.invoke(app, ["--json", "--fleet", str(fleet), "fleet", verb])
    assert result.exit_code == 0, _text(result)
    doc = json.loads(result.stdout)
    assert doc["ok"] is True and doc["command"] == f"fleet {verb}"
    assert doc["data"][f"{verb}ed"] == int(work)
    if not work:
        text = cli.invoke(app, ["--fleet", str(fleet), "fleet", verb])
        assert text.exit_code == result.exit_code and _git(fleet, "rev-parse", "HEAD") == head


def test_self_update_prints_one_document_with_no_work(checkout) -> None:  # noqa: F811
    result = cli.invoke(app, ["--json", "self", "update", "--to", "v1.0.0"])
    assert result.exit_code == 0, _text(result)
    data = json.loads(result.stdout)["data"]
    assert (data["old"], data["new"]) == ("v1.0.0", "v1.0.0")

