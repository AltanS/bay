"""Regression tests: ops, build, prune, healthcheck and validate (P2-26 to P2-41).

The fleets here are made up. Addresses are RFC 5737 documentation addresses.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import typer
import yaml
from typer.testing import CliRunner

from bay_cli import secrets_check
from bay_cli.commands import build, ops, prune, validate
from bay_cli.commands.healthcheck import healthcheck as healthcheck_cmd
from bay_cli.context import Context
from bay_cli.errors import BayError
from bay_cli.healthcheck import CheckResult

MULTI = """\
[eu:vars]
region_name=eu

[eu]
eu1 ansible_host=192.0.2.1
eu2 ansible_host=192.0.2.2

[na]
na1 ansible_host=192.0.2.3

[production:children]
eu
na
"""

STAGING = """\
[eu]
stg1 ansible_host=198.51.100.1

[staging:children]
eu
"""

ONE_BOX = "[production]\nbox-1 ansible_host=192.0.2.10\n"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _fleet(tmp_path: Path, hosts: dict[str, str], services: dict | None = None) -> Context:
    root = tmp_path / "fleet"
    _write(root / "group_vars" / "all" / "main.yml", "stack_name: demo\n")
    for name, text in hosts.items():
        _write(root / "hosts" / name, text)
    _write(
        root / "group_vars" / "all" / "services.yml",
        yaml.safe_dump(
            {"services": services if services is not None else {"app": {"image": "nginx:1"}},
             "accessories": {}}
        ),
    )
    bay_dir = tmp_path / "framework"
    bay_dir.mkdir(exist_ok=True)
    return Context.for_fleet_root(root, bay_dir)


#: As bay_cli.cli registers the playbook verbs.
_PASSTHROUGH = {
    "allow_extra_args": True,
    "allow_interspersed_args": False,
    "ignore_unknown_options": True,
}


def _invoke(command, args: list[str], cx: Context):
    app = typer.Typer()
    extra = _PASSTHROUGH if command in (ops.deploy, ops.provision, ops.restore) else None
    app.command(context_settings=extra)(command)
    return CliRunner().invoke(app, args, obj=cx)


class Calls(list):
    """A fake ``_run_on_host``: keeps each call and answers with ``stdout``."""

    def __init__(self, stdout: str = "") -> None:
        super().__init__()
        self.stdout = stdout

    def __call__(self, env, cmd, **kwargs):
        self.append({"env": env, "cmd": cmd, **kwargs})
        return SimpleNamespace(stdout=self.stdout, returncode=0)


@pytest.fixture
def calls(monkeypatch) -> Calls:
    fake = Calls()
    monkeypatch.setattr(ops, "_run_on_host", fake)
    return fake


# ── P2-26: --region ──────────────────────────────────────────────────


def test_region_limit_is_the_group_name(tmp_path):
    cx = _fleet(tmp_path, {"production": MULTI, "staging": STAGING})
    assert ops.resolve_region_limit(cx, "production", None) is None
    assert ops.resolve_region_limit(cx, "production", "eu") == "eu"  # two hosts
    assert ops.resolve_region_limit(cx, "production", "na") == "na1"  # one host
    assert ops.resolve_region_limit(cx, "staging", "eu") == "stg1"
    with pytest.raises(BayError, match="Unknown region 'na'"):
        ops.resolve_region_limit(cx, "staging", "na")


@pytest.mark.parametrize("region", ["typo", "eu1", "production"])
def test_region_limit_refuses_what_is_not_a_child_group(tmp_path, region):
    cx = _fleet(tmp_path, {"production": MULTI})
    with pytest.raises(BayError, match=f"Unknown region '{region}'") as exc:
        ops.resolve_region_limit(cx, "production", region)
    assert "eu" in str(exc.value.hint)


def test_region_limit_refuses_on_a_one_box_fleet(tmp_path):
    cx = _fleet(tmp_path, {"production": ONE_BOX})
    with pytest.raises(BayError, match="Unknown region 'eu'"):
        ops.resolve_region_limit(cx, "production", "eu")


def test_region_limit_finds_the_inventory_of_a_group_env(tmp_path):
    hosts = "[eu1]\na\nb\n[eu:children]\neu1\n[production:children]\neu\n"
    cx = _fleet(tmp_path, {"production": hosts})
    assert ops.resolve_region_limit(cx, "eu", "eu1") == "eu1"


@pytest.mark.parametrize(
    "command, args",
    [
        (ops.logs, ["app", "--region", "typo"]),
        (ops.logs, ["app", "--scrub", "--pattern", "x", "--yes", "--region", "typo"]),
        (ops.restart, ["app", "--region", "typo"]),
        (ops.restart, ["--yes", "--region", "typo"]),
    ],
)
def test_an_unknown_region_runs_nothing(tmp_path, calls, command, args):
    cx = _fleet(tmp_path, {"production": MULTI})
    result = _invoke(command, args, cx)
    assert result.exit_code != 0
    assert "Unknown region 'typo'" in str(result.exception)
    assert calls == []


@pytest.mark.parametrize("command", [ops.logs, ops.restart])
def test_a_region_reaches_all_its_hosts(tmp_path, calls, command):
    cx = _fleet(tmp_path, {"production": MULTI})
    result = _invoke(command, ["app", "--region", "eu"], cx)
    assert result.exit_code == 0, result.output
    assert [c["limit"] for c in calls] == ["eu"]


@pytest.mark.parametrize("verb", ["deploy", "provision", "restore"])
def test_playbook_verbs_refuse_an_unknown_region(tmp_path, monkeypatch, verb):
    cx = _fleet(tmp_path, {"production": MULTI})
    ran: list = []
    monkeypatch.setattr(ops, "_run_playbook", lambda *a, **k: ran.append(a))
    _quiet_deploy(monkeypatch)
    result = _invoke(getattr(ops, verb), ["--region", "typo", "production"], cx)
    assert result.exit_code != 0
    assert "Unknown region 'typo'" in str(result.exception)
    assert ran == []


def _quiet_deploy(monkeypatch) -> None:
    monkeypatch.setattr(ops, "_fleet_gate", lambda *a, **k: None)
    monkeypatch.setattr(ops, "_config_files_root", lambda *a, **k: _Null())
    monkeypatch.setattr(ops, "_show_headscale_onboarding", lambda cx: None)


class _Null:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


@pytest.mark.parametrize(
    "command, kwargs",
    [
        (build.status, {"service": None, "verbose": False}),
        (
            build.reset,
            {"service": "app", "all_services": False, "force": True, "keep_history": False},
        ),
    ],
)
@pytest.mark.parametrize("hosts", [MULTI, ONE_BOX])
def test_build_refuses_an_unknown_region(tmp_path, calls, monkeypatch, command, kwargs, hosts):
    cx = _fleet(tmp_path, {"production": hosts})
    monkeypatch.setattr(build, "context_from", lambda ctx: cx)
    with pytest.raises(BayError, match="Unknown region 'typo'"):
        command(MagicMock(), env="production", region="typo", **kwargs)
    assert calls == []


def test_build_status_reads_the_inventory_of_the_env(tmp_path, calls, monkeypatch):
    cx = _fleet(tmp_path, {"production": MULTI, "staging": STAGING})
    monkeypatch.setattr(build, "context_from", lambda ctx: cx)
    calls.stdout = "{}"
    build.status(MagicMock(), env="staging", region="eu", service=None, verbose=False)
    assert [c["limit"] for c in calls] == ["stg1"]


@pytest.mark.parametrize("region, code", [("typo", True), ("eu", False)])
def test_validate_config_age_region(tmp_path, monkeypatch, region, code):
    cx = _fleet(tmp_path, {"production": MULTI})
    seen: list = []
    monkeypatch.setattr(validate, "run_validation", lambda *a, **k: validate.ValidationResult())
    monkeypatch.setattr(
        validate, "_check_config_age_remote", lambda *a, **k: seen.append(k["limit"])
    )
    result = _invoke(validate.validate, ["--check-config-age", "--region", region], cx)
    if code:
        assert result.exit_code != 0
        assert seen == []
    else:
        assert result.exit_code == 0, result.output
        assert seen == ["eu"]


# ── P2-27: rig state per env and per host ────────────────────────────


def _state(version: str = "9.9.9", ref: str = "abc") -> str:
    return json.dumps({"bay_version": version, "consumer_ref": ref}, indent=4)


def _block(host: str, body: str, status: str = "CHANGED | rc=0 >>") -> str:
    return f"{host} | {status}\n{body}\n"


def _unreachable(host: str) -> str:
    return f'{host} | UNREACHABLE! => {{\n    "changed": false,\n    "unreachable": true\n}}\n'


@pytest.fixture
def pinned_inputs(monkeypatch):
    monkeypatch.setattr(ops.paths, "read_installed_version", lambda d: "9.9.9")
    monkeypatch.setattr(ops, "_consumer_ref", lambda root: "abc")


def test_a_staging_deploy_does_not_decide_for_production(tmp_path, calls, pinned_inputs):
    cx = _fleet(tmp_path, {"production": ONE_BOX, "staging": STAGING})
    ops._record_rig_matched(cx.framework_root, cx.fleet_root, "staging")
    calls.stdout = _block("box-1", "__MISSING__")
    assert ops._check_rig_state("production", cx.framework_root, cx.fleet_root) is True
    assert len(calls) == 1
    assert ops._check_rig_state("staging", cx.framework_root, cx.fleet_root) is False
    assert len(calls) == 1


@pytest.mark.parametrize(
    "second",
    [
        _block("eu2", _state(version="1.0.0")),
        _block("eu2", "__MISSING__"),
        _block("eu2", "{broken"),
        _unreachable("eu2"),
        _block("eu2", _state(), "FAILED | rc=1 >>"),
    ],
    ids=["old", "missing", "bad-json", "unreachable", "failed"],
)
def test_one_bad_host_means_rig_is_needed(tmp_path, calls, pinned_inputs, second):
    cx = _fleet(tmp_path, {"production": MULTI})
    calls.stdout = _block("eu1", _state()) + second
    assert ops._check_rig_state("production", cx.framework_root, cx.fleet_root) is True


def test_all_hosts_current_means_rig_is_not_needed(tmp_path, calls, pinned_inputs):
    cx = _fleet(tmp_path, {"production": MULTI})
    calls.stdout = _block("eu1", _state()) + _block("eu2", _state())
    assert ops._check_rig_state("production", cx.framework_root, cx.fleet_root) is False


def test_the_read_without_an_env_is_careful(tmp_path):
    ops._write_rig_cache(tmp_path, False, version="v", consumer_ref="r", env="production")
    assert ops._read_rig_cache(tmp_path, version="v", consumer_ref="r") is False
    ops._write_rig_cache(tmp_path, True, version="v", consumer_ref="r", env="staging")
    assert ops._read_rig_cache(tmp_path, version="v", consumer_ref="r") is True
    assert ops._read_rig_cache(tmp_path, version="v", consumer_ref="r", env="production") is False


def test_invalidate_removes_the_env_file_and_the_old_name(tmp_path):
    for env in (None, "production", "staging"):
        ops._write_rig_cache(tmp_path, False, version="v", consumer_ref="r", env=env)
    ops._write_rig_cache(tmp_path, False, version="v", consumer_ref="r")
    ops._invalidate_rig_cache(tmp_path, "production")
    assert not (tmp_path / ".rig-state-cache").exists()
    assert not (tmp_path / ".rig-state-cache-production").exists()
    assert (tmp_path / ".rig-state-cache-staging").exists()
    ops._invalidate_rig_cache(tmp_path)
    assert list(tmp_path.glob(".rig-state-cache*")) == []


def test_an_env_name_cannot_leave_the_cache_folder(tmp_path):
    cache = tmp_path / "cache"
    ops._write_rig_cache(cache, False, version="v", consumer_ref="r", env="../x")
    assert [p.parent for p in tmp_path.rglob(".rig-state-cache*")] == [cache]


@pytest.mark.parametrize(
    "args, matched",
    [
        ([], True),
        (["--region", "eu"], False),
        (["--", "-l", "eu1"], False),
        (["--", "--limit=eu1"], False),
        (["--", "--skip-tags", "traefik"], False),
        (["--", "--check"], None),
    ],
)
def test_only_a_full_deploy_records_a_match(tmp_path, monkeypatch, args, matched):
    cx = _fleet(tmp_path, {"production": MULTI})
    _quiet_deploy(monkeypatch)
    seen: list = []
    monkeypatch.setattr(ops, "_run_playbook", lambda *a, **k: None)
    monkeypatch.setattr(ops, "_check_rig_state", lambda *a: False)
    monkeypatch.setattr(ops, "_record_rig_matched", lambda *a: seen.append(True))
    monkeypatch.setattr(ops, "_invalidate_rig_cache", lambda *a: seen.append(False))
    result = _invoke(
        ops.deploy, ["--skip-validate", "--skip-healthcheck", "production", *args], cx
    )
    assert result.exit_code == 0, result.output
    assert seen == ([] if matched is None else [matched])


# ── P2-28: logs --scrub ──────────────────────────────────────────────


@pytest.fixture
def scrub(tmp_path, calls, monkeypatch):
    cx = _fleet(tmp_path, {"production": MULTI})
    executed: list = []
    monkeypatch.setattr(ops, "_scrub_execute", lambda *a: executed.append(a))

    def run(stdout: str, *, yes: bool = True):
        calls.stdout = stdout
        args = ["app", "--scrub", "--pattern", "x"] + (["--yes"] if yes else [])
        return _invoke(ops.logs, args, cx)

    return SimpleNamespace(run=run, executed=executed)


def _scan(host: str, *lines: str) -> str:
    return _block(host, "\n".join(["__BAY_SCRUB__", *lines]))


def test_scrub_counts_each_host(scrub):
    result = scrub.run(_scan("eu1", "live.log\t3") + _scan("eu2", "live.log\t0"))
    assert result.exit_code == 0, result.output
    assert "Scrubbed 3 line(s)" in result.output
    assert "eu1" in result.output
    assert len(scrub.executed) == 1
    assert scrub.executed[0][-1] == "eu1"  # only the host that has matches


@pytest.mark.parametrize("yes", [True, False])
@pytest.mark.parametrize(
    "second",
    [
        _unreachable("eu2"),
        _block("eu2", "boom", "FAILED | rc=2 >>"),
        _block("eu2", ""),
        _scan("eu2", "live.log\terror"),
    ],
    ids=["unreachable", "failed", "no-marker", "grep-error"],
)
def test_scrub_stops_on_a_host_it_cannot_read(scrub, second, yes):
    result = scrub.run(_scan("eu1", "live.log\t3") + second, yes=yes)
    assert result.exit_code == 1, result.output
    assert "eu2" in result.output
    assert "nothing to scrub" not in result.output.lower()
    assert scrub.executed == []


def test_scrub_with_no_answer_at_all_fails(scrub):
    assert scrub.run("").exit_code == 1
    assert scrub.executed == []


def test_scrub_host_without_an_archive_is_a_zero(scrub):
    result = scrub.run(_scan("eu1", "live.log\t2") + _scan("na1"))
    assert result.exit_code == 0, result.output
    assert len(scrub.executed) == 1


def test_scrub_snippet_counts_in_a_real_shell(tmp_path, monkeypatch):
    import gzip

    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "live.log").write_text("needle\nneedle\nother\n")
    with gzip.open(logs / "2026-01-01.log.gz", "wt") as fh:
        fh.write("other\n")
    monkeypatch.setattr(ops, "_archive_path_for", lambda *a: f"{logs}/")

    def shell(env, cmd, **kwargs):
        proc = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True)
        return SimpleNamespace(stdout=_block("h1", proc.stdout), returncode=proc.returncode)

    monkeypatch.setattr(ops, "_run_on_host", shell)
    problems: list[str] = []
    matched: set[str] = set()
    counts = ops._scrub_count_matches(
        "production", tmp_path, "demo", "app", "needle", None, problems=problems, matched=matched
    )
    assert problems == []
    assert matched == {"h1"}
    assert counts == {"h1: live.log": 2, "h1: 2026-01-01.log.gz": 0}

    ops._scrub_count_matches(
        "production", tmp_path, "demo", "app", "(", None, problems=problems
    )
    assert problems


# ── P2-29: dry run ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    "args",
    [["--check"], ["-C"], ["-CD"], ["-DC"], ["-vC"], ["-v", "-C"], ["-e", "a=1", "-C"]],
)
def test_check_mode(args):
    assert ops._is_dry_run(args) is True


@pytest.mark.parametrize(
    "args",
    [
        ["--diff"], ["-D"], ["-lCORE"], ["-tCaddy"], ["-eC=1"], ["-e", "C=1"],
        ["-e", "-C"], ["--limit", "-C"], ["-vlCORE"],
    ],
)
def test_not_check_mode(args):
    assert ops._is_dry_run(args) is False


@pytest.mark.parametrize("flag, probed", [("--diff", True), ("-CD", False)])
def test_deploy_uses_the_same_dry_run_rule(tmp_path, monkeypatch, flag, probed):
    cx = _fleet(tmp_path, {"production": ONE_BOX})
    _quiet_deploy(monkeypatch)
    seen: list = []
    monkeypatch.setattr(ops, "_run_playbook", lambda *a, **k: None)
    monkeypatch.setattr(ops, "_check_rig_state", lambda *a: False)
    monkeypatch.setattr(ops, "_record_rig_matched", lambda *a: seen.append("rig"))
    monkeypatch.setattr(ops, "_run_post_deploy_healthcheck", lambda *a, **k: seen.append("hc"))
    result = _invoke(ops.deploy, ["--skip-validate", "production", "--", flag], cx)
    assert result.exit_code == 0, result.output
    assert seen == (["rig", "hc"] if probed else [])


# ── P2-30: build reset ───────────────────────────────────────────────


def test_build_reset_reports_a_failed_host(tmp_path, monkeypatch, capsys):
    cx = _fleet(tmp_path, {"production": MULTI})
    monkeypatch.setattr(build, "context_from", lambda ctx: cx)
    monkeypatch.setattr(build, "_read_telegram_creds", lambda cx, env: ("t", "c"))
    audits: list[str] = []
    monkeypatch.setattr(build, "_send_telegram_audit", lambda t, c, msg: audits.append(msg))
    seen: list[str] = []

    def fake(env, cmd, **kwargs):
        seen.append(kwargs["limit"])
        if kwargs["limit"] == "eu2":
            raise BayError("Command failed")
        return SimpleNamespace(stdout="", returncode=0)

    monkeypatch.setattr(ops, "_run_on_host", fake)
    with pytest.raises(typer.Exit) as exc:
        build.reset(
            MagicMock(), service="app", env="production", region=None,
            all_services=False, force=True, keep_history=False, as_json=True,
        )
    assert exc.value.exit_code == 1
    assert seen == ["eu1", "eu2", "na1"]
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] is False
    assert doc["failed"] == [{"region": "eu", "host": "eu2", "service": "app"}]
    assert [r["host"] for r in doc["reset"]] == ["eu1", "na1"]
    assert len(audits) == 2


def test_build_reset_region_reaches_both_hosts(tmp_path, calls, monkeypatch):
    cx = _fleet(tmp_path, {"production": MULTI})
    monkeypatch.setattr(build, "context_from", lambda ctx: cx)
    monkeypatch.setattr(build, "_read_telegram_creds", lambda cx, env: ("", ""))
    build.reset(
        MagicMock(), service="app", env="production", region="eu",
        all_services=False, force=True, keep_history=False,
    )
    assert [c["limit"] for c in calls] == ["eu1", "eu2"]


# ── P2-31: prune ─────────────────────────────────────────────────────


@pytest.fixture
def inventory_vars(tmp_path, monkeypatch):
    cx = _fleet(tmp_path, {"production": ONE_BOX})
    ran: list = []
    monkeypatch.setattr(prune.ansible, "_uv_run_cmd", lambda d: [])
    monkeypatch.setattr(prune.ansible, "_collections_env", lambda d: {})
    monkeypatch.setattr(prune.runner, "run", lambda cmd, **k: ran.append(cmd))

    def hostvars(*values):
        data = {"_meta": {"hostvars": {f"h{i}": {"build_server": v} for i, v in enumerate(values)}}}
        monkeypatch.setattr(
            prune.subprocess,
            "run",
            lambda *a, **k: SimpleNamespace(returncode=0, stdout=json.dumps(data), stderr=""),
        )

    return SimpleNamespace(cx=cx, ran=ran, set=hostvars)


@pytest.mark.parametrize("value", ["", None, "   "])
def test_prune_with_an_empty_build_server_runs_nothing(inventory_vars, value):
    inventory_vars.set(value)
    result = _invoke(prune.prune, ["production"], inventory_vars.cx)
    assert result.exit_code != 0
    assert "`build_server` is not set" in str(result.exception)
    assert inventory_vars.ran == []


def test_prune_ignores_the_host_with_an_empty_value(inventory_vars):
    inventory_vars.set("", "box-1")
    result = _invoke(prune.prune, ["production"], inventory_vars.cx)
    assert result.exit_code == 0, result.output
    assert inventory_vars.ran[0][-2:] == ["--limit", "box-1"]


def test_prune_never_drops_an_empty_limit(inventory_vars, monkeypatch):
    monkeypatch.setattr(prune, "_resolve_build_server", lambda env, cx: "")
    result = _invoke(prune.prune, ["production"], inventory_vars.cx)
    assert result.exit_code != 0
    assert inventory_vars.ran == []


def test_prune_all_still_needs_no_limit(inventory_vars):
    result = _invoke(prune.prune, ["production", "--target", "all"], inventory_vars.cx)
    assert result.exit_code == 0, result.output
    assert "--limit" not in inventory_vars.ran[0]


# ── P2-32: healthcheck ───────────────────────────────────────────────


def _web(domain: str, regions: list[str] | None = None) -> dict:
    out: dict = {"image": "nginx:1", "access": "public", "domains": [domain]}
    if regions:
        out["regions"] = regions
    return out


@pytest.fixture
def probes(monkeypatch):
    seen: list[str] = []

    def fake(service, domain, path="/", **kwargs):
        seen.append(domain)
        return CheckResult(service=service, domain=domain, status=200, ok=True)

    monkeypatch.setattr("bay_cli.healthcheck.check_domain", fake)
    return seen


def _two_env_fleet(tmp_path: Path) -> Context:
    cx = _fleet(
        tmp_path,
        {
            "production": "[prod_box]\np1\n[production:children]\nprod_box\n",
            "staging": "[stg_box]\ns1\n[staging:children]\nstg_box\n",
        },
        {
            "live": _web("live.example.com", ["prod_box"]),
            "test": _web("test.example.com", ["stg_box"]),
            "both": _web("{{ domain_base }}"),
        },
    )
    group_vars = cx.fleet_root / "group_vars"
    _write(group_vars / "prod_box" / "main.yml", "domain_base: prod.example.com\n")
    _write(group_vars / "staging" / "main.yml", "domain_base: stg.example.com\n")
    return cx


@pytest.mark.parametrize(
    "env, expected",
    [
        ("production", {"live.example.com", "prod.example.com"}),
        ("staging", {"test.example.com", "stg.example.com"}),
    ],
)
def test_healthcheck_probes_only_its_env(tmp_path, probes, env, expected):
    result = _invoke(healthcheck_cmd, [env], _two_env_fleet(tmp_path))
    assert result.exit_code == 0, result.output
    assert set(probes) == expected


@pytest.mark.parametrize(
    "args, text",
    [
        (["typo"], "Unknown environment 'typo'"),
        (["production", "--service", "nope"], "nope"),
        (["production", "--service", "test"], "test"),
    ],
)
def test_healthcheck_refuses_unknown_names(tmp_path, probes, args, text):
    result = _invoke(healthcheck_cmd, args, _two_env_fleet(tmp_path))
    assert result.exit_code != 0
    assert text in str(result.exception)
    assert probes == []


@pytest.mark.parametrize("services", [{}, {"other": _web("o.example.com", ["elsewhere"])}])
def test_healthcheck_with_nothing_to_probe_prints_one_document(tmp_path, probes, services):
    from bay_cli import console

    cx = _fleet(tmp_path, {"production": ONE_BOX}, services)
    console.set_json_mode(True)
    result = _invoke(healthcheck_cmd, ["production"], cx)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["data"]["summary"]["total"] == 0


# ── P2-40: the secrets of one env ────────────────────────────────────


FLEET_TOML = """\
[boxes.p1]
env = "production"
group = "prod_box"

[boxes.s1]
env = "staging"
group = "stg_box"
"""


def _secret_env_fleet(tmp_path: Path) -> Context:
    cx = _fleet(
        tmp_path,
        {
            "production": "[prod_box]\np1\n[production:children]\nprod_box\n",
            "staging": "[stg_box]\ns1\n[staging:children]\nstg_box\n",
        },
        {
            "shop": {"image": "nginx:1", "regions": ["prod_box"], "env": {"secret": ["API_KEY"]}},
            "blog": {"image": "nginx:1", "regions": ["stg_box"], "env": {"secret": ["API_KEY"]}},
            "all-envs": {"image": "nginx:1", "env": {"secret": {"T": "SHARED_TOKEN"}}},
        },
    )
    root = cx.fleet_root
    _write(root / "bay.fleet.toml", FLEET_TOML)
    _write(
        root / "group_vars" / "production" / "secrets.yml",
        "secrets:\n  SHOP_API_KEY: a\n  SHARED_TOKEN: b\n",
    )
    _write(root / "group_vars" / "staging" / "secrets.yml", "secrets:\n  BLOG_API_KEY: c\n")
    return cx


@pytest.mark.parametrize(
    "env, missing", [("production", []), ("staging", ["SHARED_TOKEN"])]
)
def test_missing_secrets_of_one_env(tmp_path, env, missing):
    cx = _secret_env_fleet(tmp_path)
    assert [m.name for m in secrets_check.missing_secrets(cx, env)] == missing

    result = validate.ValidationResult()
    services = yaml.safe_load(cx.services_file.read_text())
    validate._validate_secret_names(
        cx.fleet_root, cx.framework_root, env, services, {}, result
    )
    assert len(result.failed) == len(missing)
    for name in missing:
        assert name in result.failed[0]


def test_env_groups_without_a_fleet_file_come_from_the_inventory(tmp_path):
    cx = _fleet(tmp_path, {"production": MULTI, "staging": STAGING})
    assert secrets_check.env_groups(cx.fleet_root, "production") == {"production", "eu", "na"}
    assert secrets_check.env_groups(cx.fleet_root, "staging") == {"staging", "eu"}
    assert secrets_check.env_groups(cx.fleet_root, "eu") >= {"eu", "production"}
    assert "na" not in secrets_check.env_groups(cx.fleet_root, "eu")
    assert secrets_check.env_groups(cx.fleet_root, "nowhere") is None


# ── P2-41: the vault and vars of the validated env ───────────────────


USERS_OK = "users:\n  - name: admin\n    groups: [ssh-access]\n    keys: [ssh-ed25519 AAAA a]\n"


def _validation_fleet(tmp_path: Path, files: dict[str, str]) -> Context:
    services = {
        "app": {
            "image": "nginx:1",
            "access": "public",
            "domains": ["app.example.com"],
            "ports": {"internal": 80},
            "env": {"secret": ["API_KEY"]},
        },
        "site": {
            "access": "public",
            "domains": ["site.example.com"],
            "ports": {"internal": 80},
            "build": {
                "strategy": "local",
                "repo": "https://github.com/example/site.git",
                "token": "{{ secrets.GIT_TOKEN }}",
            },
        },
    }
    cx = _fleet(
        tmp_path,
        {
            "production": "[production]\np1 ansible_host=192.0.2.10\n",
            "staging": "[staging]\ns1 ansible_host=198.51.100.10\n",
        },
        services,
    )
    vault = "secrets:\n  APP_API_KEY: a\n  GIT_TOKEN: t\n"
    base = {
        "all/main.yml": "stack_name: demo\nletsencrypt_email: ops@example.com\n",
        "all/users.yml": USERS_OK,
        "production/secrets.yml": vault,
        "staging/secrets.yml": vault,
    }
    for rel, text in {**base, **files}.items():
        _write(cx.fleet_root / "group_vars" / rel, text)
    return cx


@pytest.fixture
def no_network(monkeypatch):
    monkeypatch.setattr(validate, "_check_git_repos", lambda *a, **k: None)
    monkeypatch.setattr(validate, "_check_docker_images", lambda *a, **k: None)


def _failures(cx: Context, env: str) -> str:
    result = validate.run_validation(cx.fleet_root, env, show_banner=False)
    return "\n".join(result.failed)


def test_the_base_validation_fleet_passes(tmp_path, no_network):
    cx = _validation_fleet(tmp_path, {})
    assert _failures(cx, "production") == ""
    assert _failures(cx, "staging") == ""


def test_an_empty_staging_secret_fails_staging_only(tmp_path, no_network):
    cx = _validation_fleet(
        tmp_path,
        {"staging/secrets.yml": 'secrets:\n  APP_API_KEY: ""\n  GIT_TOKEN: t\n'},
    )
    failed = _failures(cx, "staging")
    assert "empty: 'APP_API_KEY'" in failed
    assert "group_vars/staging/secrets.yml" in failed
    assert _failures(cx, "production") == ""


def test_a_missing_staging_build_token_fails(tmp_path, no_network):
    cx = _validation_fleet(tmp_path, {"staging/secrets.yml": "secrets:\n  APP_API_KEY: a\n"})
    failed = _failures(cx, "staging")
    assert "references GIT_TOKEN" in failed
    assert "group_vars/staging/secrets.yml" in failed


def test_an_empty_production_email_is_not_hidden_by_staging(tmp_path, no_network):
    cx = _validation_fleet(
        tmp_path,
        {
            "production/main.yml": 'letsencrypt_email: ""\n',
            "staging/main.yml": "letsencrypt_email: s@example.com\n",
        },
    )
    assert "group_vars/production/main.yml: empty" in _failures(cx, "production")


def test_a_keyless_production_user_is_not_hidden_by_all(tmp_path, no_network):
    keyless = "users:\n  - name: admin\n    groups: [ssh-access]\n    keys: []\n"
    cx = _validation_fleet(tmp_path, {"production/users.yml": keyless})
    failed = _failures(cx, "production")
    assert "group_vars/production/users.yml: user 'admin'" in failed
    assert _failures(cx, "staging") == ""


def test_a_token_only_in_production_is_found(tmp_path, no_network):
    cx = _validation_fleet(
        tmp_path, {"all/secrets.yml": "secrets:\n  OTHER: x\n"}
    )
    assert _failures(cx, "production") == ""


def test_the_box_group_vault_wins_for_its_group(tmp_path, no_network):
    cx = _validation_fleet(
        tmp_path,
        {"prod_box/secrets.yml": 'secrets:\n  APP_API_KEY: ""\n  GIT_TOKEN: t\n'},
    )
    _write(cx.fleet_root / "bay.fleet.toml", FLEET_TOML)
    _write(
        cx.fleet_root / "hosts" / "production",
        "[prod_box]\np1 ansible_host=192.0.2.10\n[production:children]\nprod_box\n",
    )
    failed = _failures(cx, "production")
    assert "group_vars/prod_box/secrets.yml" in failed
