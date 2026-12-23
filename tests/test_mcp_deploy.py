"""The tools that change boxes, the quoted secrets of a log stream, and the server's end.

``bay`` is a small script here that writes down its command line. The tests that ask what
a command line *means* give it to the real CLI, with the step that reaches a box replaced.
"""
from __future__ import annotations

import contextlib
import io
import json
import shlex
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from bay_cli import plan as planmod
from bay_cli.cli import app
from bay_cli.commands import ops, project_cmd
from bay_cli.mcp import operations, tools_deploy
from bay_cli.mcp.config import McpConfig
from bay_cli.mcp.knowledge import CLI_TO_MCP
from bay_cli.mcp.operations import OperationManager, set_operation_manager
from bay_cli.mcp.registry import McpRegistry, ToolContext
from bay_cli.mcp.runner import FORBIDDEN_FLAGS
from bay_cli.mcp.scrub import _MAX_QUOTED_LINES, REDACTED, SecretScrubber
from bay_cli.mcp.server import BayMcpServer
from bay_cli.mcp.tools_deploy import register
from bay_cli.mcp.tools_ops import register as register_ops

LONG = 30.0
PLAN_ID = "0123456789ab"
DEPLOY_TOOLS = {"bay_up", "bay_rollback", "bay_deploy", "bay_restart"}

FAKE_BAY = """\
import json, os, signal, sys, time
if "FAKE_STUBBORN" in os.environ:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
with open(os.environ["FAKE_CALLS"], "a") as calls:
    calls.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd()}) + "\\n")
time.sleep(float(os.environ.get("FAKE_SLEEP", "0")))
print("Infrastructure unchanged", file=sys.stderr)
print("{}")
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
"""

SERVICES = """\
services:
  web: {image: registry.example.com/web}
  worker: {image: registry.example.com/worker}
  traefik: {image: registry.example.com/not-the-proxy}
accessories:
  postgres: {image: "postgres:17"}
"""

INVENTORY = """\
[production:children]
eu
na

[eu]
192.0.2.10

[na]
192.0.2.20
"""


# ── a fleet, a fake bay, a server ───────────────────────────────────────────


def git(repo: Path, *args: str) -> str:
    identity = ("-c", "user.name=Test", "-c", "user.email=test@example.com")
    done = subprocess.run(
        ["git", *identity, *args], cwd=repo, capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def commit(repo: Path, message: str = "change") -> None:
    git(repo, "commit", "-q", "--allow-empty", "-m", message)


@pytest.fixture(autouse=True)
def calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[], list[Any]]]:
    """Every command line that reached ``bay``. No test sees a real fleet or a real bay."""
    for name in ("HOME", "XDG_RUNTIME_DIR"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(name, str(tmp_path / name))
    for name in ("BAY_FLEET", "BAY_FLEET_NAME", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(name, raising=False)
    log = tmp_path / "calls"
    log.touch()
    monkeypatch.setenv("FAKE_CALLS", str(log))
    monkeypatch.setattr(tools_deploy, "_cached_infra_choice", lambda *_a, **_k: False)
    script = tmp_path / "fake_bay.py"
    script.write_text(FAKE_BAY)
    set_operation_manager(OperationManager(command=(sys.executable, "-P", str(script))))
    yield lambda: [json.loads(line) for line in log.read_text().splitlines()]
    set_operation_manager(None)


@pytest.fixture
def fleet(tmp_path: Path) -> Path:
    root = tmp_path / "demo"
    (root / "group_vars" / "all").mkdir(parents=True)
    (root / "hosts").mkdir()
    (root / "bay.fleet.toml").write_text('name = "demo"\n')
    (root / "group_vars" / "all" / "services.yml").write_text(SERVICES)
    (root / "hosts" / "production").write_text(INVENTORY)
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    commit(root, "fleet")
    return root


def call(fleet: Path, name: str, mode: Any = "deploy", /, **arguments: Any) -> dict[str, Any]:
    """The structured result of one tool call, with ``isError`` in it."""
    registry = McpRegistry()
    register_ops(registry)
    register(registry)
    config = McpConfig(mode=mode, startup_fleet_dir=fleet, startup_fleet_name="demo")
    params = {"name": name, "arguments": arguments}
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    reply = BayMcpServer(config, registry=registry).handle_message(message)
    assert reply is not None
    result = reply["result"]
    return {**result["structuredContent"], "isError": result["isError"]}


def refusal(result: dict[str, Any]) -> tuple[str, str | None]:
    assert result["isError"] is True
    return result["error"]["code"], result["error"].get("reason")


def save_plan(fleet: Path, verdict: str = "auto", **fields: Any) -> str:
    """A saved plan with a true hash, so that the real ``bay approve`` takes it."""
    plan = {
        "project": "web", "env": "staging", "verdict": verdict, "blockers": [],
        "steps": [], **fields,
    }  # fmt: skip
    plan["plan_sha256"] = planmod.body_sha256(plan)
    plan_id = plan["plan_id"] = plan["plan_sha256"][:12]
    (fleet / "plans").mkdir(exist_ok=True)
    (fleet / "plans" / f"{plan_id}.json").write_text(json.dumps(plan))
    return plan_id


def only_call(calls: Callable[[], list[Any]], fleet: Path) -> list[str]:
    """The arguments of the one ``bay`` run, after the fleet."""
    (seen,) = calls()
    assert seen["cwd"] == str(fleet)
    assert seen["argv"][0] == f"--fleet={fleet}"
    return seen["argv"][1:]


# ── modes ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("mode", ["knowledge", "read-only", "deploy"])
def test_the_tools_are_listed_in_deploy_mode_only(mode):
    registry = McpRegistry()
    register(registry)
    listed = {spec.name: spec for spec in registry.list_tools(mode)}
    assert set(listed) == (DEPLOY_TOOLS if mode == "deploy" else set())
    for spec in listed.values():
        assert spec.annotations == {"readOnlyHint": False, "destructiveHint": True}


@pytest.mark.parametrize("mode", ["knowledge", "read-only"])
def test_a_direct_call_in_another_mode_is_refused(mode, fleet, calls):
    arguments: dict[str, dict[str, Any]] = {
        "bay_up": {"plan_id": save_plan(fleet)},
        "bay_rollback": {"env": "staging", "project": "web"},
        "bay_deploy": {"playbook": "deploy", "env": "production"},
        "bay_restart": {"env": "production", "services": ["web"]},
    }
    assert set(arguments) == DEPLOY_TOOLS
    for name, args in arguments.items():
        assert refusal(call(fleet, name, mode, **args))[0] == "MUTATION_DISABLED"
    assert calls() == []


def test_the_skill_names_the_same_tools():
    for name in DEPLOY_TOOLS | {"bay_op_cancel"}:
        assert f"| `{name}` | deploy |" in CLI_TO_MCP


def test_no_tool_takes_a_flag_that_switches_off_a_check(fleet, calls):
    registry = McpRegistry()
    register(registry)
    for spec in registry.list_tools("deploy"):
        assert spec.input_schema["additionalProperties"] is False
        names = {name.replace("_", "-") for name in spec.input_schema["properties"]}
        assert names.isdisjoint(flag.removeprefix("--") for flag in FORBIDDEN_FLAGS)
    result = call(fleet, "bay_up", plan_id=save_plan(fleet), allow_dirty=True)
    assert refusal(result)[0] == "VALIDATION_ERROR"
    assert calls() == []


def test_the_fleet_argument_stays_inside_the_boundary(fleet, calls):
    result = call(fleet, "bay_up", plan_id=save_plan(fleet), fleet="other")
    assert refusal(result)[0] == "FLEET_OUT_OF_BOUNDS"
    assert calls() == []


# ── bay_up ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "plan_id",
    ["", "../../etc/pas", "0123456789a", "0123456789abc", "0123456789AB", "0123456789ab\n",
     "--force", None, 5],
)  # fmt: skip
def test_up_refuses_what_is_not_a_plan_id(plan_id, fleet, calls):
    assert refusal(call(fleet, "bay_up", plan_id=plan_id))[0] == "VALIDATION_ERROR"
    assert refusal(call(fleet, "bay_up"))[0] == "VALIDATION_ERROR"
    assert calls() == []


def test_up_refuses_an_unknown_and_a_damaged_plan(fleet, calls):
    assert refusal(call(fleet, "bay_up", plan_id=PLAN_ID))[0] == "NOT_FOUND"
    (fleet / "plans").mkdir()
    (fleet / "plans" / f"{PLAN_ID}.json").write_text("[]")
    assert refusal(call(fleet, "bay_up", plan_id=PLAN_ID))[0] == "VALIDATION_ERROR"
    assert calls() == []


@pytest.mark.parametrize(
    ("project", "options"), [("web", ["--project=web"]), (None, [])], ids=["project", "whole env"]
)
def test_up_takes_env_and_project_from_the_plan(project, options, fleet, calls):
    plan_id = save_plan(fleet, project=project)
    result = call(fleet, "bay_up", plan_id=plan_id, wait_seconds=45)
    assert (result["status"], result["kind"], result["isError"]) == ("succeeded", "bay_up", False)
    assert result["mutating"] is True and result["box_touched"] is True
    assert result["metadata"]["plan_id"] == plan_id
    argv = only_call(calls, fleet)
    assert argv == ["up", *options, f"--plan-id={plan_id}", "--json", "--", "staging"]


@pytest.mark.parametrize("field", ["env", "project"])
def test_up_does_not_trust_the_names_in_a_plan_file(field, fleet, calls):
    plan_id = save_plan(fleet, **{field: "--allow-dirty"})
    assert refusal(call(fleet, "bay_up", plan_id=plan_id))[0] == "VALIDATION_ERROR"
    assert calls() == []


def test_up_waits_for_a_human_approval(fleet, calls):
    plan_id = save_plan(fleet, "approve")
    result = call(fleet, "bay_up", plan_id=plan_id)
    assert refusal(result)[0] == "APPROVAL_REQUIRED"
    command = result["error"]["command"]
    assert command == f'bay --fleet {fleet} approve {plan_id} --reason "<why>"'
    assert command in result["error"]["hint"]

    # An approval of another plan body does not count, as in `bay up`.
    approval = fleet / "plans" / f"{plan_id}.approved"
    for text in ("", "{}", json.dumps({"plan_sha256": "0" * 64})):
        approval.write_text(text)
        assert refusal(call(fleet, "bay_up", plan_id=plan_id))[0] == "APPROVAL_REQUIRED"
    assert calls() == []

    # The printed command works as it is, from any folder.
    approval.unlink()
    done = CliRunner().invoke(app, shlex.split(command)[1:])
    assert done.exit_code == 0, done.output
    assert approval.is_file()
    assert call(fleet, "bay_up", plan_id=plan_id, wait_seconds=45)["status"] == "succeeded"
    assert len(calls()) == 1


def test_up_refuses_a_blocked_a_stale_and_an_unknown_verdict(fleet, calls):
    plan_id = save_plan(fleet, "blocked", blockers=["a secret is missing"])
    (fleet / "plans" / f"{plan_id}.approved").write_text("{}")
    blocked = call(fleet, "bay_up", plan_id=plan_id)
    assert refusal(blocked) == ("POLICY_REFUSED", "PLAN_BLOCKED")
    assert blocked["error"]["blockers"] == ["a secret is missing"]
    for verdict in ("stale", "", "AUTO"):
        result = call(fleet, "bay_up", plan_id=save_plan(fleet, verdict, env=f"e{len(verdict)}"))
        assert refusal(result) == ("POLICY_REFUSED", "PLAN_STALE")
    assert calls() == []


def test_up_does_not_remove_a_project(fleet, calls):
    """``bay up --plan-id`` also applies a plan of ``bay remove``."""
    result = call(fleet, "bay_up", plan_id=save_plan(fleet, remove={"scope": "project"}))
    assert refusal(result)[0] == "DENYLISTED_OPERATION"
    assert calls() == []


def test_up_reports_exit_44_as_deployed(fleet, monkeypatch):
    monkeypatch.setenv("FAKE_EXIT", "44")
    result = call(fleet, "bay_up", plan_id=save_plan(fleet), wait_seconds=45)
    assert (result["status"], result["exit_code"], result["isError"]) == ("warning", 44, False)
    assert result["box_touched"] is True and result["receipt_unpushed"] is True
    assert "Do not deploy again" in result["next_actions"][0]


def test_a_failed_up_is_an_error(fleet, monkeypatch):
    monkeypatch.setenv("FAKE_EXIT", "42")
    result = call(fleet, "bay_up", plan_id=save_plan(fleet), wait_seconds=45)
    assert (result["status"], result["box_touched"], result["isError"]) == ("failed", False, True)


def test_a_slow_up_returns_its_operation_id(fleet, monkeypatch):
    monkeypatch.setenv("FAKE_SLEEP", "1")
    result = call(fleet, "bay_up", plan_id=save_plan(fleet), wait_seconds=0)
    assert (result["status"], result["isError"]) == ("running", False)
    done = call(fleet, "bay_op_status", operation_id=result["operation_id"], wait_seconds=45)
    assert done["status"] == "succeeded"
    too_long = call(fleet, "bay_up", plan_id=save_plan(fleet), wait_seconds=46)
    assert refusal(too_long)[0] == "VALIDATION_ERROR"


# ── bay_rollback ────────────────────────────────────────────────────────────

INJECTIONS = ["--force", "--allow-dirty", "-f", "a b", "a;b", "../x", "a\n", ""]


@pytest.mark.parametrize("value", INJECTIONS)
@pytest.mark.parametrize("field", ["env", "project", "to"])
def test_rollback_refuses_flags_and_shell_syntax(field, value, fleet, calls):
    arguments = {"env": "staging", "project": "web", "to": "1a2b3c4d", field: value}
    assert refusal(call(fleet, "bay_rollback", **arguments))[0] == "VALIDATION_ERROR"
    assert calls() == []


@pytest.mark.parametrize(
    ("to", "options"),
    [(None, []), ("previous", []), ("1a2b3c4d5e6f", ["--to=1a2b3c4d5e6f"])],
)
def test_rollback_command_line(to, options, fleet, calls):
    arguments = {} if to is None else {"to": to}
    result = call(
        fleet, "bay_rollback", env="staging", project="web", wait_seconds=45, **arguments
    )
    assert (result["status"], result["mutating"]) == ("succeeded", True)
    assert result["metadata"]["to"] == (to or "previous")
    argv = only_call(calls, fleet)
    assert argv == ["rollback", "--project=web", *options, "--json", "--", "staging"]


def test_rollback_needs_a_project(fleet):
    assert refusal(call(fleet, "bay_rollback", env="staging"))[0] == "VALIDATION_ERROR"


# ── bay_deploy ──────────────────────────────────────────────────────────────


def deploy(fleet: Path, **arguments: Any) -> dict[str, Any]:
    arguments = {"playbook": "deploy", "env": "production", "wait_seconds": 45, **arguments}
    return call(fleet, "bay_deploy", **arguments)


def test_deploy_is_a_check_run_unless_told_otherwise(fleet, calls):
    result = deploy(fleet)
    assert (result["status"], result["isError"]) == ("succeeded", False)
    assert result["mutating"] is False and result["box_touched"] is False
    assert result["metadata"]["check_only"] is True
    assert result["metadata"]["fleet_head_sha"] == git(fleet, "rev-parse", "HEAD")
    assert f'check_operation_id="{result["operation_id"]}"' in result["next_actions"][0]
    assert only_call(calls, fleet) == ["deploy", "--", "production", "--check"]


ALL_OPTIONS = {"rig": True, "tags": ["traefik", "nftables,headscale"], "region": "eu"}


@pytest.mark.parametrize(
    ("arguments", "argv"),
    [
        ({}, ["deploy", "--", "production"]),
        (
            ALL_OPTIONS,
            ["deploy", "--rig", "--tags=headscale,nftables,traefik", "--region=eu", "--",
             "production"],
        ),
        (
            {"playbook": "provision", "tags": ["crowdsec"]},
            ["provision", "--tags=crowdsec", "--", "production"],
        ),
    ],
)  # fmt: skip
def test_a_live_run_repeats_its_check_run(arguments, argv, fleet, calls):
    check = deploy(fleet, **arguments)
    live = deploy(
        fleet, **arguments, check_only=False, check_operation_id=check["operation_id"]
    )
    assert (live["status"], live["mutating"], live["box_touched"]) == ("succeeded", True, True)
    assert live["metadata"]["check_only"] is False
    assert [seen["argv"][1:] for seen in calls()] == [[*argv, "--check"], argv]


def test_the_order_of_the_tags_does_not_matter(fleet):
    check = deploy(fleet, tags=["b", "a"])["operation_id"]
    live = deploy(fleet, tags=["a,b", "b"], check_only=False, check_operation_id=check)
    assert live["status"] == "succeeded"


def test_a_live_run_needs_a_check_run(fleet, calls):
    assert refusal(deploy(fleet, check_only=False)) == ("APPROVAL_REQUIRED", "CHECK_REQUIRED")
    unknown = "op-20260101T000000000-00000000"
    result = deploy(fleet, check_only=False, check_operation_id=unknown)
    assert refusal(result) == ("APPROVAL_REQUIRED", "CHECK_REQUIRED")
    assert "check_only=true" in result["error"]["hint"]
    result = deploy(fleet, check_only=False, check_operation_id="../../x")
    assert refusal(result)[0] == "VALIDATION_ERROR"
    assert calls() == []


def test_a_failed_or_running_check_run_does_not_count(fleet, monkeypatch, calls):
    monkeypatch.setenv("FAKE_EXIT", "2")
    failed = deploy(fleet)
    assert failed["isError"] is True and "next_actions" not in failed
    monkeypatch.setenv("FAKE_EXIT", "0")
    monkeypatch.setenv("FAKE_SLEEP", "1")
    running = deploy(fleet, wait_seconds=0)
    for check, status in ((failed, "failed"), (running, "running")):
        result = deploy(fleet, check_only=False, check_operation_id=check["operation_id"])
        assert refusal(result) == ("APPROVAL_REQUIRED", "CHECK_REQUIRED")
        assert result["error"]["check_status"] == status
    call(fleet, "bay_op_status", operation_id=running["operation_id"], wait_seconds=45)
    assert len(calls()) == 2


def test_a_cancelled_check_run_does_not_count_even_with_exit_0(fleet, monkeypatch, calls):
    monkeypatch.setenv("FAKE_STUBBORN", "1")
    monkeypatch.setenv("FAKE_SLEEP", "1")
    check = deploy(fleet, wait_seconds=0)["operation_id"]
    deadline = time.monotonic() + LONG
    while not calls():
        assert time.monotonic() < deadline
        time.sleep(0.02)
    call(fleet, "bay_op_cancel", operation_id=check)
    ended = call(fleet, "bay_op_status", operation_id=check, wait_seconds=45)
    assert (ended["exit_code"], ended["cancel_requested"]) == (0, True)
    result = deploy(fleet, check_only=False, check_operation_id=check)
    assert refusal(result) == ("APPROVAL_REQUIRED", "CHECK_REQUIRED")


def test_another_operation_is_no_check_run(fleet):
    up = call(fleet, "bay_up", plan_id=save_plan(fleet), wait_seconds=45)
    check = deploy(fleet)
    live = deploy(fleet, check_only=False, check_operation_id=check["operation_id"])
    for other in (up, live):
        assert other["status"] == "succeeded"
        result = deploy(fleet, check_only=False, check_operation_id=other["operation_id"])
        assert refusal(result) == ("APPROVAL_REQUIRED", "CHECK_REQUIRED")


@pytest.mark.parametrize(
    ("changed", "arguments"),
    [
        (["playbook"], {"playbook": "provision"}),
        (["env"], {"env": "staging"}),
        (["rig"], {"rig": True}),
        (["tags"], {"tags": ["traefik"]}),
        (["region"], {"region": "eu"}),
        (["rig", "region"], {"rig": True, "region": "eu"}),
    ],
)
def test_a_check_run_with_other_arguments_does_not_count(changed, arguments, fleet, calls):
    check = deploy(fleet)["operation_id"]
    result = deploy(fleet, **arguments, check_only=False, check_operation_id=check)
    assert refusal(result) == ("APPROVAL_REQUIRED", "CHECK_MISMATCH")
    assert result["error"]["changed"] == changed
    assert len(calls()) == 1


def test_a_check_run_of_another_commit_does_not_count(fleet, calls):
    check = deploy(fleet)["operation_id"]
    commit(fleet)
    result = deploy(fleet, check_only=False, check_operation_id=check)
    assert refusal(result) == ("APPROVAL_REQUIRED", "PLAN_STALE")
    assert len(calls()) == 1


def test_a_live_run_does_not_pull_an_unchecked_commit(fleet, tmp_path, calls):
    """``bay deploy`` fast-forwards the fleet first, so HEAD alone is not enough."""
    remote, other = tmp_path / "remote.git", tmp_path / "other"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    git(fleet, "remote", "add", "origin", str(remote))
    git(fleet, "push", "-q", "-u", "origin", "main")
    check = deploy(fleet)["operation_id"]
    assert deploy(fleet, check_only=False, check_operation_id=check)["status"] == "succeeded"

    git(tmp_path, "clone", "-q", str(remote), str(other))
    commit(other, "from another machine")
    git(other, "push", "-q")
    result = deploy(fleet, check_only=False, check_operation_id=check)
    assert refusal(result) == ("APPROVAL_REQUIRED", "PLAN_STALE")

    remote.rename(tmp_path / "gone.git")
    result = deploy(fleet, check_only=False, check_operation_id=check)
    assert refusal(result)[0] == "POLICY_REFUSED"
    assert len(calls()) == 2


def test_a_fleet_without_git_gets_no_live_run(tmp_path, calls):
    bare = tmp_path / "bare"
    bare.mkdir()
    (bare / "bay.fleet.toml").write_text('name = "demo"\n')
    check = deploy(bare)
    assert check["status"] == "succeeded"
    result = deploy(bare, check_only=False, check_operation_id=check["operation_id"])
    assert refusal(result)[0] == "POLICY_REFUSED"
    assert len(calls()) == 1


@pytest.mark.parametrize(
    "arguments",
    [
        *({"env": value} for value in [*INJECTIONS, "production,staging"]),
        *({"region": value} for value in INJECTIONS),
        *({"tags": [value]} for value in [*INJECTIONS, "ok -- -e x=1", "a=b", ",a"]),
        {"tags": ["ok", "--skip-validate"]},
        {"tags": []},
        {"tags": "traefik"},
        {"playbook": "restore"},
        {"playbook": "provision", "rig": True},
        {"extra_args": ["-e", "x=1"]},
        {"check_only": 0},
    ],
)
def test_deploy_refuses_unsafe_arguments(arguments, fleet, calls):
    assert refusal(deploy(fleet, **arguments))[0] == "VALIDATION_ERROR"
    assert calls() == []


# ── bay_restart ─────────────────────────────────────────────────────────────


def test_restart_names_every_service(fleet, calls):
    result = call(
        fleet, "bay_restart", env="production", services=["web", "worker"], region="na",
        wait_seconds=45,
    )  # fmt: skip
    assert (result["status"], result["mutating"]) == ("succeeded", True)
    argv = only_call(calls, fleet)
    assert argv == ["restart", "--env=production", "--region=na", "--", "web", "worker"]


@pytest.mark.parametrize(
    "services",
    [
        [], None, "web", ["postgres"], ["headscale"], ["bayd"], ["crowdsec"], ["watchtower"],
        ["bay-webhook"], ["nope"], ["web", "nope"], ["web", "web"], ["--yes"], ["web", "--force"],
        ["-y"], ["web worker"], ["web;id"], [""],
        ["traefik"],  # it is in services.yml, but the container of that name is the proxy
    ],
)  # fmt: skip
def test_restart_takes_app_services_only(services, fleet, calls):
    result = call(fleet, "bay_restart", env="production", services=services)
    assert refusal(result)[0] == "VALIDATION_ERROR"
    assert calls() == []


def test_restart_lists_what_it_can_restart(fleet):
    error = call(fleet, "bay_restart", env="production", services=["web", "postgres"])["error"]
    assert (error["unknown"], error["available"]) == (["postgres"], ["web", "worker"])


@pytest.mark.parametrize("field", ["env", "region"])
@pytest.mark.parametrize("value", INJECTIONS)
def test_restart_refuses_flags_in_names(field, value, fleet, calls):
    arguments = {"env": "production", "services": ["web"], field: value}
    assert refusal(call(fleet, "bay_restart", **arguments))[0] == "VALIDATION_ERROR"
    assert calls() == []


def test_restart_refuses_an_unknown_region(fleet, calls):
    """``bay restart`` drops it, and would restart the service on every box."""
    result = call(fleet, "bay_restart", env="production", services=["web"], region="asia")
    assert refusal(result)[0] == "VALIDATION_ERROR"
    assert calls() == []


@pytest.mark.parametrize(
    ("text", "code"),
    [
        (None, "NOT_FOUND"),
        ("services: [", "POLICY_REFUSED"),
        ("services: !!python/object/apply:os.system [id]", "POLICY_REFUSED"),
        ("[]", "VALIDATION_ERROR"),
        ("services: [web]", "VALIDATION_ERROR"),
    ],
)
def test_restart_with_a_bad_services_file(text, code, fleet, calls):
    path = fleet / "group_vars" / "all" / "services.yml"
    path.unlink()
    if text is not None:
        path.write_text(text)
    result = call(fleet, "bay_restart", env="production", services=["web"])
    assert refusal(result)[0] == code
    assert calls() == []


# ── what the real CLI makes of the command lines ────────────────────────────


def test_no_command_line_has_a_forbidden_flag_or_a_log(fleet, calls):
    call(fleet, "bay_up", plan_id=save_plan(fleet), wait_seconds=45)
    call(fleet, "bay_rollback", env="staging", project="web", to="1a2b3c4d", wait_seconds=45)
    check = deploy(fleet, **ALL_OPTIONS)["operation_id"]
    deploy(fleet, **ALL_OPTIONS, check_only=False, check_operation_id=check)
    call(fleet, "bay_restart", env="production", services=["web"], wait_seconds=45)
    assert len(calls()) == 5
    for seen in calls():
        flags = {arg.partition("=")[0] for arg in seen["argv"] if arg.startswith("--")}
        assert flags.isdisjoint(FORBIDDEN_FLAGS | {"--log", "--offline"})


@pytest.mark.parametrize("playbook", ["deploy", "provision"])
def test_check_mode_reaches_ansible(playbook, fleet, calls, monkeypatch):
    """The check that matters most: without ``--check`` a check run is a deploy."""
    options = {"tags": ["traefik"], "region": "eu", "playbook": playbook}
    check = deploy(fleet, **options)["operation_id"]
    live = deploy(fleet, **options, check_only=False, check_operation_id=check)
    assert live["status"] == "succeeded"

    runs: list[Any] = []
    gates: list[bool] = []
    monkeypatch.setattr(
        ops, "_fleet_gate", lambda ctx, *_a, **_k: gates.append(ops._is_dry_run(ctx.args))
    )
    monkeypatch.setattr(
        ops, "_run_playbook", lambda _cx, *args, **_k: runs.append(SimpleNamespace(args=args))
    )
    monkeypatch.setattr(ops, "_show_headscale_onboarding", lambda _cx: None)
    valid = SimpleNamespace(total_issues=0)
    monkeypatch.setattr("bay_cli.commands.validate.run_validation", lambda *_a, **_k: valid)
    for seen in calls():
        done = CliRunner().invoke(app, seen["argv"])
        assert done.exit_code == 0, done.output
    assert gates == [True, False]
    for run, checked in zip(runs, (True, False), strict=True):
        name, env, tags, extra = run.args
        assert (name, env, tags) == (playbook, "production", "traefik")
        assert extra[:2] == ["-l", "192.0.2.10"]
        assert ("--check" in extra) is checked


def test_the_cli_reads_up_rollback_and_restart_as_meant(fleet, calls, monkeypatch):
    plan_id = save_plan(fleet)
    call(fleet, "bay_up", plan_id=plan_id, wait_seconds=45)
    call(fleet, "bay_rollback", env="staging", project="web", to="1a2b3c4d", wait_seconds=45)
    restart = {"env": "production", "services": ["web", "worker"], "region": "na"}
    call(fleet, "bay_restart", **restart, wait_seconds=45)

    applied: list[Any] = []
    hosts: list[Any] = []
    monkeypatch.setattr(
        project_cmd, "_apply", lambda _ctx, *args, **options: applied.append((args, options))
    )
    monkeypatch.setattr(
        ops, "_run_on_host", lambda env, cmd, **options: hosts.append((env, cmd, options["limit"]))
    )
    for seen in calls():
        done = CliRunner().invoke(app, seen["argv"])
        assert done.exit_code == 0, done.output
    # which, env, project, at/to, plan_id, force, reason, allow_unsupported, json, push
    up, rollback = applied
    assert up[0][:10] == (
        "up", "staging", "web", None, plan_id, False, None, False, True, True,
    )  # fmt: skip
    assert rollback[0][:10] == (
        "rollback", "staging", "web", "1a2b3c4d", None, False, None, False, True, True,
    )  # fmt: skip
    for _, options in applied:
        assert not any(options.values())
    assert hosts == [("production", "docker restart web worker", "192.0.2.20")]


# ── quoted secrets in a log stream ──────────────────────────────────────────


def feed(text: str) -> list[str]:
    stream = SecretScrubber().stream()
    return [stream.feed(line) for line in text.splitlines(keepends=True)]


@pytest.mark.parametrize(
    "text",
    [
        'DB_PASSWORD="line1\nhunter2"\n',
        "DB_PASSWORD='line1\nhunter2'\n",
        '  - export API_TOKEN="line1\r\n\r\nhunter2"\r\n',
        'secret_key: "line1\\\n  hunter2\\" hunter2\nhunter2"\n',
        "password: 'it''s\nhunter2''\nhunter2'\n",
        'PASSWORD=\\"line1\nhunter2\\"\n',
    ],
)
def test_a_quoted_secret_over_several_lines_is_scrubbed(text):
    lines = feed("before\n" + text + "after=1\n")
    assert "hunter2" not in "".join(lines) and "line1" not in "".join(lines)
    assert (lines[0], lines[-1]) == ("before\n", "after=1\n")
    assert len(lines) == len(text.splitlines()) + 2


def test_the_rest_of_the_closing_line_is_scrubbed_as_usual():
    lines = feed("TOKEN='line1\nline2' port=80 API_KEY=hunter2 user=bob\n")
    assert lines[1] == f"{REDACTED}' port=80 API_KEY={REDACTED} user=bob\n"


def test_a_quote_that_never_closes_does_not_hide_the_log():
    text = 'PASSWORD="line1\n' + "".join(f"line {n}\n" for n in range(200))
    lines = feed(text)
    assert lines[1 : _MAX_QUOTED_LINES + 1] == [REDACTED + "\n"] * _MAX_QUOTED_LINES
    assert lines[_MAX_QUOTED_LINES + 1 :] == text.splitlines(keepends=True)[_MAX_QUOTED_LINES + 1 :]


@pytest.mark.parametrize(
    "line",
    ['PASSWORD="closed"', "password: ''", "password: '' # none", 'token: ""', "user: 'open",
     "it's a password", 'TASK [Check the "token] ***'],
)  # fmt: skip
def test_other_quotes_open_nothing(line):
    assert feed(f"{line}\nplain text\n")[1] == "plain text\n"


def test_a_private_key_as_a_quoted_value():
    begin, end = ("-----" + word + " RSA PRIVATE" + " KEY-----" for word in ("BEGIN", "END"))
    body = "RkFLRQ" * 8 + "\n"
    for closing in (f'{end}"\n', f'{end}\n"\n'):
        lines = feed(f'TLS_PRIVATE_KEY="{begin}\n' + body * 100 + closing + "after\n")
        assert "RkFLRQ" not in "".join(lines)
        assert lines[-1] == "after\n"


# ── the end of the server ───────────────────────────────────────────────────


def start(manager: OperationManager, fleet: Path, *, mutating: bool) -> str:
    context = ToolContext(config=McpConfig(mode="deploy"))
    return manager.start(
        "test", ["x"], fleet_dir=fleet, mutating=mutating, wait_seconds=0, ctx=context
    ).operation_id


def interrupt(*_args: Any) -> None:
    raise KeyboardInterrupt


@pytest.mark.parametrize("ending", ["eof", "ctrl-c"])
def test_the_end_stops_reads_and_leaves_changes_alone(ending, fleet, monkeypatch):
    monkeypatch.setenv("FAKE_SLEEP", "2")
    manager = operations.get_operation_manager()
    change = start(manager, fleet, mutating=True)
    monkeypatch.setenv("FAKE_SLEEP", "60")
    read = start(manager, fleet, mutating=False)

    server = BayMcpServer(registry=McpRegistry())
    if ending == "eof":
        assert server.serve(io.BytesIO(), io.BytesIO()) is True
    else:
        monkeypatch.setattr(server, "_accept", interrupt)
        with pytest.raises(KeyboardInterrupt):
            server.serve(io.BytesIO(b"{}\n"), io.BytesIO())
    stopped = manager.get_status(read, wait_seconds=LONG, fleet_dir=fleet)
    assert (stopped.status, stopped.exit_code) == ("cancelled", -signal.SIGTERM)
    done = manager.get_status(change, wait_seconds=LONG, fleet_dir=fleet)
    assert (done.status, done.cancel_requested) == ("succeeded", False)


def test_the_exit_hook_does_not_signal_a_second_time(monkeypatch):
    """A runner takes a second SIGTERM as "send SIGKILL"."""
    calls: list[str] = []
    manager = OperationManager()
    monkeypatch.setattr(manager, "on_server_shutdown", lambda: calls.append("stop"))
    set_operation_manager(manager)
    BayMcpServer(registry=McpRegistry()).serve(io.BytesIO(), io.BytesIO())
    operations._shut_down()
    assert calls == ["stop"]


def test_a_failing_stop_does_not_hide_how_the_server_ended(monkeypatch):
    def broken() -> None:
        raise OSError("boom")

    manager = OperationManager()
    monkeypatch.setattr(manager, "on_server_shutdown", broken)
    server = BayMcpServer(registry=McpRegistry())
    set_operation_manager(manager)
    assert server.serve(io.BytesIO(), io.BytesIO()) is True
    set_operation_manager(manager)
    monkeypatch.setattr(server, "_accept", interrupt)
    with pytest.raises(KeyboardInterrupt):
        server.serve(io.BytesIO(b"{}\n"), io.BytesIO())


def test_a_server_that_started_nothing_ends_without_a_manager():
    set_operation_manager(None)
    BayMcpServer(registry=McpRegistry()).serve(io.BytesIO(), io.BytesIO())
    assert operations._manager is None


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_stops_the_reads_of_a_real_server(signum, fleet):
    """The caller ends with ``os._exit``, as ``bay mcp`` does, so no exit hook helps."""
    code = f"""
import os, sys
from pathlib import Path
from bay_cli.mcp import operations
from bay_cli.mcp.config import McpConfig
from bay_cli.mcp.registry import McpRegistry, ToolContext
from bay_cli.mcp.server import BayMcpServer
command = (sys.executable, "-c", "import time; time.sleep(60)")
operations.set_operation_manager(operations.OperationManager(command=command))
snapshot = operations.get_operation_manager().start(
    "bay_plan", ["plan"], fleet_dir=Path({str(fleet)!r}), mutating=False, wait_seconds=0,
    ctx=ToolContext(config=McpConfig()))
class Server(BayMcpServer):
    def _accept(self, *args):
        print(snapshot.operation_id, flush=True)
try:
    Server(registry=McpRegistry()).serve()
except KeyboardInterrupt:
    os._exit(130)
"""
    server = subprocess.Popen(
        [sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    assert server.stdin is not None and server.stdout is not None
    try:
        server.stdin.write("{}\n")
        server.stdin.flush()
        operation_id = server.stdout.readline().strip()
        server.send_signal(signum)
        assert server.wait(timeout=LONG) == 130
    finally:
        server.kill()
        server.wait()
        with contextlib.suppress(OSError):
            server.stdin.close()
        server.stdout.close()
    found = OperationManager().get_status(operation_id, wait_seconds=LONG, fleet_dir=fleet)
    assert (found.status, found.exit_code) == ("cancelled", -signal.SIGTERM)
