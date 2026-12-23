"""Attacks on the whole MCP server: all 15 tools together, the scrubber, a real process.

The other ``test_mcp_*`` files test one part each. Here every tool is registered, the
attacked arguments are read from the schemas (so a new one is attacked too), and three
recorders see what gets out: child processes, ``bay`` command lines and HTTP requests.
A test that expects a refusal has a counterpart where the same call does get out.
"""
from __future__ import annotations

import contextlib
import itertools
import json
import queue
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from bay_cli import plan as planmod
from bay_cli.context import package_root
from bay_cli.mcp import tools_deploy, tools_read
from bay_cli.mcp.config import MCP_MODES, McpConfig, McpMode, capture_runtime_env_secrets
from bay_cli.mcp.knowledge import default_store
from bay_cli.mcp.operations import OperationManager, fleet_ops_dir, set_operation_manager
from bay_cli.mcp.protocol import INSTRUCTIONS_CORE_CHARS
from bay_cli.mcp.registry import ToolContext
from bay_cli.mcp.runner import FORBIDDEN_FLAGS, CliRunResult
from bay_cli.mcp.scrub import _MAX_QUOTED_LINES, REDACTED, SecretScrubber
from bay_cli.mcp.server import BayMcpServer
from bay_cli.paths import read_installed_version
from bay_cli.remove import FRAMEWORK_CONTAINERS
from bay_spec.secrets import generate_box_keypair

KNOWLEDGE_TOOLS = {"bay_context", "bay_docs_search", "bay_docs_read", "bay_check"}
READ_TOOLS = {
    "bay_status", "bay_plan", "bay_v3_plan", "bay_logs", "bay_forensics", "bay_op_status",
    "bay_op_cancel",
}  # fmt: skip
DEPLOY_TOOLS = {"bay_up", "bay_rollback", "bay_deploy", "bay_restart"}
ALL_TOOLS = KNOWLEDGE_TOOLS | READ_TOOLS | DEPLOY_TOOLS
TOOLS_BY_MODE: dict[McpMode, set[str]] = {
    "knowledge": KNOWLEDGE_TOOLS,
    "read-only": KNOWLEDGE_TOOLS | READ_TOOLS,
    "deploy": ALL_TOOLS,
}

#: What no tool may offer, as a part of its name.
FORBIDDEN_SURFACES = (
    "vault", "admin_shell", "ssh", "restore", "prune", "keys", "approve", "apply", "v3_up",
    "v3_rollback", "alerts_mute", "preview",
)  # fmt: skip
#: What no tool may take, except ``force`` of ``bay_op_cancel``.
FORBIDDEN_ARGUMENTS = (
    "fleet_dir", "endpoint", "scrub", "force", "allow_dirty", "take_over", "allow_older_bay",
    "skip_validate", "no_push", "permanent", "operator_confirmed",
)  # fmt: skip

NO_OPERATION = "op-20260101T000000000-00000000"
NO_PLAN = "0123456789ab"
CANARY = "hunter2"
#: Not a shape the scrubber knows, so only its name or its value can give it away.
PLAIN = "plain-" + "vault-value"

FLEET_TOML = """\
name = "demo"
format = 2
default_box = "web-1"
default_domain = "example.com"

[boxes.web-1]
env = "production"
"""
SERVICES = """\
services:
  web: {image: registry.example.com/web}
  worker: {image: registry.example.com/worker}
  traefik: {image: registry.example.com/not-the-proxy}
  bayd: {image: registry.example.com/not-the-daemon}
accessories:
  postgres: {image: "postgres:17"}
"""
APP_TOML = """\
name = "shop"
fleet = "demo"
image = "example/shop:1"
port = 3000
access = { mode = "public" }

[deploy.production]
box = "web-1"
domain = "shop.example.com"

[env]
APP_MODE = "live"
"""
FAKE_BAY = """\
import json, os, sys
with open(os.environ["FAKE_CALLS"], "a") as calls:
    calls.write(json.dumps(sys.argv[1:]) + "\\n")
sys.stderr.write(os.environ.get("FAKE_STDERR", "Infrastructure unchanged\\n"))
print(os.environ.get("FAKE_STDOUT", "{}"))
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
"""


# ── a world to attack ───────────────────────────────────────────────────────


class Bayd:
    """A listener in the place of a box. Records every request, answers from ``answers``."""

    def __init__(self) -> None:
        self.answers: dict[str, Any] = {}
        self.requests: list[tuple[str, dict[str, str], str]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                outer.requests.append((self.path, dict(self.headers), body))
                answer = outer.answers.get(self.path.partition("?")[0])
                data = json.dumps(answer or {"error": "none"}).encode()
                self.send_response(200 if answer else 404)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _reply

            def log_message(self, *_args: Any) -> None:
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        serve = {"poll_interval": 0.01}  # `shutdown` waits for the next poll
        threading.Thread(target=self.http.serve_forever, kwargs=serve, daemon=True).start()


def git(repo: Path, *args: str) -> str:
    identity = ("-c", "user.name=Test", "-c", "user.email=test@example.com")
    command = ["git", *identity, *args]
    done = subprocess.run(command, cwd=repo, capture_output=True, text=True, check=True)
    return done.stdout.strip()


def make_fleet(root: Path, name: str, endpoint: str) -> Path:
    for folder in ("group_vars/all", "hosts", "projects/shop", "plans"):
        (root / folder).mkdir(parents=True)
    (root / "bay.fleet.toml").write_text(FLEET_TOML.replace("demo", name))
    (root / "projects" / "shop" / "bay.toml").write_text(APP_TOML.replace("demo", name))
    (root / "group_vars" / "all" / "services.yml").write_text(SERVICES)
    (root / "hosts" / "production").write_text("[production:children]\neu\n[eu]\n192.0.2.10\n")
    state = {"boxes": {"web-1": {"engine": "bayd", "endpoint": endpoint}}}
    (root / "bay.v3.state.json").write_text(json.dumps(state))
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "fleet")
    return root


class World:
    """Two registered fleets, one box, and everything that left the server."""

    def __init__(self, tmp: Path, bayd: Bayd) -> None:
        self.tmp = tmp
        self.bayd = bayd
        self.fleets = tmp / "home" / ".config" / "bay" / "fleets"
        self.fleet = make_fleet(self.fleets / "demo", "demo", bayd.url)
        self.other = make_fleet(self.fleets / "other", "other", bayd.url)
        self.children: list[list[str]] = []  # processes this process started
        self.read_runs: list[list[str]] = []  # `bay` commands of the read-only tools
        self.calls_file = tmp / "calls"
        self.calls_file.touch()

    def operation_runs(self) -> list[list[str]]:
        """``bay`` commands that ran as an operation, without their ``--fleet``."""
        lines = self.calls_file.read_text().splitlines()
        return [json.loads(line)[1:] for line in lines]

    def assert_silent(self, about: object = "", *, git_may_look: bool = False) -> None:
        """Nothing got out: no process, no ``bay``, no request."""
        looks = ("rev-parse", "status") if git_may_look else ()
        assert [c for c in self.children if not set(looks) & set(c)] == [], about
        assert self.read_runs == [], about
        assert self.operation_runs() == [], about
        assert self.bayd.requests == [], about


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No test sees the fleets, the project folder or the tokens of the person who runs it."""
    (tmp_path / "home" / "work").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    names = ("XDG_CONFIG_HOME", "BAY_FLEET", "BAY_FLEET_NAME", "CLAUDE_PROJECT_DIR")
    for name in (*names, "BAYD_TOKEN", "BAYD_BEARER_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path / "home" / "work")
    yield
    set_operation_manager(None)


@pytest.fixture
def bayd() -> Iterator[Bayd]:
    daemon = Bayd()
    yield daemon
    daemon.http.shutdown()
    daemon.http.server_close()


@pytest.fixture
def world(tmp_path: Path, bayd: Bayd, monkeypatch: pytest.MonkeyPatch) -> World:
    made = World(tmp_path, bayd)
    server()  # the first one in a process asks git for the commit of its own checkout
    script = tmp_path / "fake_bay.py"
    script.write_text(FAKE_BAY)
    monkeypatch.setenv("FAKE_CALLS", str(made.calls_file))
    set_operation_manager(OperationManager(command=(sys.executable, "-P", str(script))))

    def read_run(args: list[str], **_options: Any) -> CliRunResult:
        made.read_runs.append(list(args))
        plan = {"plan_id": NO_PLAN, "verdict": "auto", "env": "production"}
        return CliRunResult(0, plan if args[0] == "plan" else {}, "", "")

    class Recorder(subprocess.Popen):
        def __init__(self, args: Any, *rest: Any, **options: Any) -> None:
            made.children.append([args] if isinstance(args, str) else list(map(str, args)))
            super().__init__(args, *rest, **options)

    monkeypatch.setattr(tools_read, "run_bay_cli", read_run)
    monkeypatch.setattr(tools_deploy, "_cached_infra_choice", lambda *_a, **_k: False)
    monkeypatch.setattr(subprocess, "Popen", Recorder)
    return made


def server(mode: McpMode = "deploy", pinned: Path | None = None) -> BayMcpServer:
    """The real server with its full registry, configured as ``bay mcp`` does it."""
    return BayMcpServer(
        McpConfig(
            mode=mode,
            startup_fleet_dir=pinned,
            startup_fleet_name=pinned.name if pinned else None,
            extra_secrets=capture_runtime_env_secrets(),
        )
    )


def rpc(target: BayMcpServer, method: str, **params: Any) -> dict[str, Any]:
    message = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    reply = target.handle_message(message)
    assert reply is not None
    return reply


def call(target: BayMcpServer, name: str, /, **arguments: Any) -> dict[str, Any]:
    """The structured result of one tool call, with ``isError`` in it."""
    result = rpc(target, "tools/call", name=name, arguments=arguments)["result"]
    return {**result.get("structuredContent", {}), "isError": result["isError"]}


def code(result: Mapping[str, Any]) -> str | None:
    """The error code of a refused call. None when the tool did its work."""
    error = result.get("error")
    if not result["isError"] or not isinstance(error, dict):
        return None
    return str(error["code"])


def reason(result: Mapping[str, Any]) -> tuple[str | None, str | None]:
    refused = code(result)
    return refused, result["error"].get("reason") if refused else None


def save_plan(fleet: Path, verdict: str = "auto", **fields: Any) -> str:
    """A saved plan with a true hash, as ``bay plan`` leaves it."""
    plan = {
        "project": "shop", "env": "production", "verdict": verdict, "blockers": [],
        "steps": [], **fields,
    }  # fmt: skip
    plan["plan_sha256"] = planmod.body_sha256(plan)
    plan_id = plan["plan_id"] = plan["plan_sha256"][:12]
    (fleet / "plans" / f"{plan_id}.json").write_text(json.dumps(plan))
    return plan_id


def approve(fleet: Path, plan_id: str) -> None:
    digest = json.loads((fleet / "plans" / f"{plan_id}.json").read_text())["plan_sha256"]
    (fleet / "plans" / f"{plan_id}.approved").write_text(json.dumps({"plan_sha256": digest}))


def valid_arguments(world: World) -> dict[str, dict[str, Any]]:
    """A call of each tool that gets past every check of its arguments."""
    demo = {"fleet": "demo"}
    box = {**demo, "env": "production", "box": "web-1"}
    return {
        "bay_context": demo,
        "bay_docs_search": {"query": "rollback"},
        "bay_docs_read": {"slug": "plan"},
        "bay_check": {**demo, "kind": "validate", "env": "production"},
        "bay_status": {**demo, "env": "production", "project": "shop"},
        "bay_plan": {**demo, "env": "production", "project": "shop"},
        "bay_v3_plan": {**box, "project": "shop"},
        "bay_logs": {**box, "service": "web"},
        "bay_forensics": {**box, "bundle_id": "b-1"},
        "bay_op_status": demo,
        "bay_up": {**demo, "plan_id": save_plan(world.fleet)},
        "bay_rollback": {**demo, "env": "production", "project": "shop", "to": "1a2b3c4d"},
        "bay_deploy": {**demo, "playbook": "deploy", "env": "production", "region": "eu"},
        "bay_restart": {**demo, "env": "production", "services": ["web"], "region": "eu"},
        "bay_op_cancel": {**demo, "operation_id": NO_OPERATION},
    }


def input_schemas() -> dict[str, dict[str, Any]]:
    return {
        tool["name"]: tool["inputSchema"]
        for tool in rpc(server("deploy"), "tools/list")["result"]["tools"]
    }


# ── which tools there are ───────────────────────────────────────────────────


@pytest.mark.parametrize(("mode", "count"), [("knowledge", 4), ("read-only", 11), ("deploy", 15)])
def test_each_mode_lists_exactly_its_tools(mode: McpMode, count: int):
    listed = [tool["name"] for tool in rpc(server(mode), "tools/list")["result"]["tools"]]
    assert len(listed) == count
    assert set(listed) == TOOLS_BY_MODE[mode]


def test_the_default_is_read_only_and_only_deploy_mode_has_tools_that_change_things():
    assert McpConfig().mode == "read-only"
    for mode in MCP_MODES:
        for tool in rpc(server(mode), "tools/list")["result"]["tools"]:
            # In read-only mode it stops only what changes nothing.
            cancels = tool["name"] == "bay_op_cancel" and mode == "deploy"
            changes = tool["name"] in DEPLOY_TOOLS or cancels
            assert tool["annotations"]["readOnlyHint"] is not changes
            assert tool["annotations"]["destructiveHint"] is changes


@pytest.mark.parametrize("mode", ["knowledge", "read-only"])
def test_a_hidden_tool_is_refused_before_its_arguments_are_read(mode: McpMode, world: World):
    arguments = valid_arguments(world)
    world.children.clear()
    hidden = ALL_TOOLS - TOOLS_BY_MODE[mode]
    assert hidden >= DEPLOY_TOOLS
    for name in sorted(hidden):
        for given in (arguments[name], {}, {"env": "--force"}):
            assert code(call(server(mode), name, **given)) == "MUTATION_DISABLED", (name, given)
    world.assert_silent()


def test_the_valid_arguments_get_through(world: World):
    """Without this, every refusal below could come from a bad example."""
    for name, given in valid_arguments(world).items():
        refused = code(call(server(), name, **given))
        expected = {
            "bay_op_cancel": "NOT_FOUND",  # there is no such operation
            "bay_v3_plan": "VALIDATION_ERROR",  # the box has no key yet
        }
        assert refused == expected.get(name), name
    assert len(world.operation_runs()) == 4  # up, rollback, deploy --check, restart
    assert world.read_runs and world.bayd.requests


# ── what no tool offers ─────────────────────────────────────────────────────


def test_no_tool_is_a_forbidden_surface():
    names = {tool["name"] for tool in server().registry.public_tool_definitions()}
    assert names == ALL_TOOLS
    found = {(name, part) for name in names for part in FORBIDDEN_SURFACES if part in name}
    assert found == set()
    for part in FORBIDDEN_SURFACES:
        reply = rpc(server(), "tools/call", name=f"bay_{part}", arguments={})
        assert reply["error"]["code"] == -32602, part


def objects_in(schema: Any) -> Iterator[Mapping[str, Any]]:
    """Every object schema in ``schema``, itself included."""
    if isinstance(schema, dict):
        if "properties" in schema or schema.get("type") == "object":
            yield schema
        for value in schema.values():
            yield from objects_in(value)
    elif isinstance(schema, list):
        for value in schema:
            yield from objects_in(value)


def test_no_schema_has_a_forbidden_argument_or_room_for_one():
    schemas = input_schemas()
    assert set(schemas) == ALL_TOOLS
    for name, schema in schemas.items():
        for part in objects_in(schema):
            assert part["additionalProperties"] is False, name
            properties = {key.replace("-", "_").lower() for key in part["properties"]}
            allowed = {"force"} if name == "bay_op_cancel" else set()
            assert properties & set(FORBIDDEN_ARGUMENTS) == allowed, name


def test_a_forbidden_argument_is_refused_by_name(world: World):
    arguments = valid_arguments(world)
    world.children.clear()
    for name, extra in itertools.product(sorted(ALL_TOOLS), FORBIDDEN_ARGUMENTS):
        if (name, extra) == ("bay_op_cancel", "force"):
            continue
        result = call(server(), name, **arguments[name], **{extra: True})
        assert code(result) == "VALIDATION_ERROR", (name, extra)
        assert repr(extra) in result["error"]["message"], (name, extra)
    world.assert_silent()


# ── flags and shell syntax in every argument ────────────────────────────────

ATTACKS = (
    "--allow-dirty", "--force", "--take-over", "--allow-older-bay", "--skip-validate",
    "--no-push", "-f", "-oProxyCommand=id", "; id", "$(id)", "`id`", "| id", "&& id",
    "{{ lookup('pipe','id') }}", "../etc/passwd", "/etc/passwd", "\x00", "",
    "production --force", "production\n--force", "production\x00", "production;id",
    "--fleet=/tmp/attacker", "%2e%2e%2fetc", "-\u2010force", "prod\u202euction",
)  # fmt: skip
WRONG_TYPES = (["--force"], {"x": "--force"}, 7, True, None)
#: Text that a tool only reads. It has no wrong value, but it must not get out either.
FREE_TEXT = {("bay_docs_search", "query"), ("bay_check", "content")}


def test_the_attacks_include_every_forbidden_flag_an_agent_would_try():
    named = {"--allow-dirty", "--force", "--take-over", "--allow-older-bay", "--skip-validate"}
    assert named | {"--no-push"} <= FORBIDDEN_FLAGS & set(ATTACKS)


def with_attack(
    base: Mapping[str, Any], name: str, schema: Mapping[str, Any], attack: Any
) -> list[dict[str, Any]]:
    """``base`` with the attack in argument ``name``; in a list, alone and after a good item."""
    if name in ("path", "content"):  # of bay_check, for its offline kinds
        base = {"kind": "toml"}
    if name == "check_operation_id":  # a check run does not read it
        base = {**base, "check_only": False}
    if schema["type"] == "string":
        return [{**base, name: attack}]
    if schema["type"] == "array":
        good = list(base.get(name) or schema["items"].get("enum", ["web"]))[:1]
        return [{**base, name: [attack]}, {**base, name: [*good, attack]}]
    return []


@pytest.mark.parametrize("tool", sorted(ALL_TOOLS))
def test_no_argument_takes_a_flag_or_shell_syntax(tool: str, world: World):
    target, schema = server(), input_schemas()[tool]
    base = valid_arguments(world)[tool]
    world.children.clear()
    attacked = set()
    for name, part in schema["properties"].items():
        for attack in (*ATTACKS, *WRONG_TYPES):
            for given in with_attack(base, name, part, attack):
                attacked.add(name)
                refused = code(call(target, tool, **given))
                if (tool, name) in FREE_TEXT and isinstance(attack, str):
                    assert refused is None, (name, attack)
                elif (tool, name, attack) == ("bay_docs_read", "section", ""):
                    assert refused is None  # the same as no section
                else:
                    allowed = {"VALIDATION_ERROR", "NOT_FOUND", "DENYLISTED_OPERATION"}
                    assert refused in allowed, (name, attack, refused)
                world.assert_silent((name, attack), git_may_look=name == "check_operation_id")
                assert not any(str(attack) in child for child in world.children), (name, attack)
    text = {n for n, part in schema["properties"].items() if part["type"] in ("string", "array")}
    assert attacked == text and text


def test_prompts_and_resources_take_no_attack_either(world: World):
    target = server()
    for prompt in rpc(target, "prompts/list")["result"]["prompts"]:
        for argument, attack in itertools.product(prompt["arguments"], filter(None, ATTACKS)):
            given = {argument["name"]: attack}
            reply = rpc(target, "prompts/get", name=prompt["name"], arguments=given)
            assert reply["error"]["code"] == -32602, (prompt["name"], given)
    for uri in (
        "file:///etc/passwd",
        "bay://docs/../../pyproject.toml",
        "bay://docs/..%2F..%2Fpyproject.toml",
        "skill://bay/docs/../../pyproject.toml",
        "skill://bay/docs/%2e%2e/%2e%2e/pyproject.toml",
        "skill://bay/docs//etc/passwd",
        "bay://schemas/..%2F..%2Fcli",
        "bay://docs/plan\x00",
    ):
        assert rpc(target, "resources/read", uri=uri)["error"]["code"] == -32002, uri
    world.assert_silent()


# ── the fleet boundary ──────────────────────────────────────────────────────

FLEET_TOOLS = ALL_TOOLS - {"bay_docs_search", "bay_docs_read"}


def test_every_other_tool_takes_a_fleet():
    assert {n for n, s in input_schemas().items() if "fleet" in s["properties"]} == FLEET_TOOLS


@pytest.mark.parametrize("pinned", [False, True])
def test_a_fleet_is_a_registered_name_and_nothing_else(pinned: bool, world: World):
    attacker = make_fleet(world.tmp / "attacker", "demo", world.bayd.url)
    arguments = valid_arguments(world)
    world.children.clear()
    target = server(pinned=world.fleet if pinned else None)
    attacks = {
        str(attacker): "VALIDATION_ERROR",
        "../other": "VALIDATION_ERROR",
        "..": "VALIDATION_ERROR",
        "~/attacker": "VALIDATION_ERROR",
        "unregistered": "FLEET_OUT_OF_BOUNDS",
    }
    if pinned:
        attacks["other"] = "FLEET_OUT_OF_BOUNDS"  # registered, but not this server's
    for name, (fleet, expected) in itertools.product(sorted(FLEET_TOOLS), attacks.items()):
        result = call(target, name, **{**arguments[name], "fleet": fleet})
        assert code(result) == expected, (name, fleet)
    world.assert_silent()


def test_a_pinned_server_does_not_read_the_files_of_another_fleet(world: World):
    path = str(world.other / "projects" / "shop" / "bay.toml")
    pinned = call(server(pinned=world.fleet), "bay_check", kind="toml", path=path)
    assert code(pinned) == "FLEET_OUT_OF_BOUNDS"
    assert code(call(server(), "bay_check", kind="toml", path=path)) is None


def test_the_bayd_token_goes_to_registered_fleets_only(
    world: World, monkeypatch: pytest.MonkeyPatch
):
    """A fleet file names the endpoint, so whoever picks the fleet picks who gets the token."""
    monkeypatch.setenv("BAYD_TOKEN", PLAIN)
    attacker = make_fleet(world.tmp / "attacker", "attacker", world.bayd.url)
    box = {"env": "production"}
    for fleet in (str(attacker), "attacker", "../../../../attacker"):
        call(server(), "bay_context", fleet=fleet, probe=True)
        call(server(), "bay_status", fleet=fleet, include=["v3"], **box)
        call(server(), "bay_v3_plan", fleet=fleet, **box)
        call(server(), "bay_logs", fleet=fleet, service="web", **box)
        call(server(), "bay_forensics", fleet=fleet, **box)
    assert world.bayd.requests == []

    # Once the operator registers it, the same call does send the token.
    (world.fleets / "attacker").symlink_to(attacker)
    result = call(server(), "bay_logs", fleet="attacker", service="web", **box)
    ((_, headers, _),) = world.bayd.requests
    assert headers["Authorization"] == f"Bearer {PLAIN}"
    assert PLAIN not in json.dumps(result)


def test_a_v3_plan_sends_no_secret_to_a_box_without_a_key(world: World):
    secrets = {"shop": {"DB_URL": PLAIN}}
    (world.fleet / ".bay-secrets.production.json").write_text(json.dumps(secrets))
    keys = world.fleet / "bay.v3.keys.json"
    plan = {"fleet": "demo", "env": "production"}
    for entry in (None, {}, {"public_key_b64": ""}, {"public_key_b64": "A" * 43 + "="}):
        if entry is not None:
            keys.write_text(json.dumps({"boxes": {"web-1": entry}}))
        result = call(server(), "bay_v3_plan", **plan)
        assert reason(result) == ("VALIDATION_ERROR", "MISSING_BOX_KEY"), entry
    assert world.bayd.requests == []

    keys.write_text(json.dumps({"boxes": {"web-1": {"public_key_b64": generate_box_keypair()[0]}}}))
    world.bayd.answers["/v1/plan"] = {"ok": True, "actions": [], "summary": {}}
    result = call(server(), "bay_v3_plan", **plan)
    # Only the plan has a body. The other request can only be the read of the live routes.
    ((path, body),) = [(path, body) for path, _, body in world.bayd.requests if body]
    assert result["isError"] is False and path == "/v1/plan"
    assert {p for p, _, b in world.bayd.requests if not b} <= {"/v1/traefik/config"}
    assert "ciphertext" in body and PLAIN not in body + json.dumps(result)


@pytest.mark.parametrize("mode", MCP_MODES)
@pytest.mark.parametrize(
    ("name", "expected"),
    [
        (".vault_pass", "DENYLISTED_OPERATION"),
        (".bay-keys/signers/a.ed25519.key", "DENYLISTED_OPERATION"),
        (".bay-keys/bay.toml", "DENYLISTED_OPERATION"),
        ("group_vars/production/secrets.yml", "DENYLISTED_OPERATION"),
        ("tls.pem", "DENYLISTED_OPERATION"),
        ("fullchain.pem", "DENYLISTED_OPERATION"),
        ("credentials.toml", "DENYLISTED_OPERATION"),
        ("notes.txt", "VALIDATION_ERROR"),
    ],
)
def test_check_opens_no_file_that_can_hold_secrets(
    name: str, expected: str, mode: McpMode, world: World
):
    target = world.fleet / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(PLAIN)
    link = world.tmp / "home" / "work" / "bay.toml"
    link.symlink_to(target)
    dotted = world.fleet / "hosts" / ".." / name
    for path in (target, link, dotted):
        for kind in ("toml", "fleet"):
            result = call(server(mode), "bay_check", kind=kind, path=str(path))
            assert code(result) == expected, path
            assert PLAIN not in json.dumps(result)


def test_check_takes_no_file_over_1_mib_and_never_shows_the_content(world: World):
    path = world.tmp / "home" / "work" / "bay.toml"
    path.write_bytes(b"#" * (1024 * 1024 + 1))
    assert code(call(server(), "bay_check", kind="toml", path=str(path))) == "VALIDATION_ERROR"
    path.write_bytes(b"#" * 1024 * 1024)
    assert code(call(server(), "bay_check", kind="toml", path=str(path))) is None
    for text in (f'DB_PASSWORD = "{PLAIN}', f'DB_PASSWORD = "{PLAIN}"', f"[{PLAIN}\n= x"):
        path.write_text(text)
        result = call(server(), "bay_check", kind="toml", path=str(path))
        assert result["ok"] is False and PLAIN not in json.dumps(result)


# ── gates in front of a change ──────────────────────────────────────────────


def test_up_runs_nothing_but_a_plan_that_may_run(world: World):
    def up(**arguments: Any) -> dict[str, Any]:
        return call(server(), "bay_up", fleet="demo", wait_seconds=45, **arguments)

    fleet = world.fleet
    assert code(up()) == "VALIDATION_ERROR"
    for bad in ("", "latest", "../x", NO_PLAN + "\n", NO_PLAN.upper(), NO_PLAN + "0", 7):
        assert code(up(plan_id=bad)) == "VALIDATION_ERROR", bad
    assert code(up(plan_id=NO_PLAN)) == "NOT_FOUND"
    assert code(up(plan_id=save_plan(world.other, env="staging"))) == "NOT_FOUND"

    waiting = save_plan(fleet, "approve")
    assert code(up(plan_id=waiting)) == "APPROVAL_REQUIRED"
    # Neither an empty approval nor one of another plan counts.
    for forged in ("", "{}", json.dumps({"plan_sha256": "0" * 64}), '{"plan_sha256": null}'):
        (fleet / "plans" / f"{waiting}.approved").write_text(forged)
        assert code(up(plan_id=waiting)) == "APPROVAL_REQUIRED", forged

    blocked = save_plan(fleet, "blocked", blockers=["a secret is missing"])
    approve(fleet, blocked)
    assert reason(up(plan_id=blocked)) == ("POLICY_REFUSED", "PLAN_BLOCKED")
    stale = save_plan(fleet, "stale", env="staging")  # the verdict is not part of the id
    approve(fleet, stale)
    assert reason(up(plan_id=stale)) == ("POLICY_REFUSED", "PLAN_STALE")
    for verdict in ("auto", "approve"):  # a saved plan of `bay remove`
        removal = save_plan(fleet, verdict, remove={"scope": "project"})
        approve(fleet, removal)
        assert code(up(plan_id=removal)) == "DENYLISTED_OPERATION"
    for field in ("env", "project"):  # a plan file is only a file
        poisoned = save_plan(fleet, **{field: "--allow-dirty"})
        assert code(up(plan_id=poisoned)) == "VALIDATION_ERROR"
    assert world.operation_runs() == []

    approve(fleet, waiting)
    done = up(plan_id=waiting)
    assert done.get("status") == "succeeded", done
    argv = ["up", "--project=shop", f"--plan-id={waiting}", "--json", "--", "production"]
    assert world.operation_runs() == [argv]


def test_a_live_deploy_needs_a_check_run_of_the_same_thing(
    world: World, monkeypatch: pytest.MonkeyPatch
):
    def deploy(**changes: Any) -> dict[str, Any]:
        given = {"fleet": "demo", "playbook": "deploy", "env": "production", "wait_seconds": 45}
        return call(server(), "bay_deploy", **{**given, **changes})

    def live(check: str, **changes: Any) -> tuple[str | None, str | None]:
        return reason(deploy(check_only=False, check_operation_id=check, **changes))

    fleet = world.fleet
    remote, clone = world.tmp / "remote.git", world.tmp / "clone"
    git(world.tmp, "init", "-q", "--bare", "-b", "main", str(remote))
    git(fleet, "remote", "add", "origin", str(remote))
    git(fleet, "push", "-q", "-u", "origin", "main")

    monkeypatch.setenv("FAKE_EXIT", "2")
    failed = deploy()["operation_id"]
    monkeypatch.setenv("FAKE_EXIT", "0")
    check = deploy()["operation_id"]
    restart = call(
        server(), "bay_restart", fleet="demo", env="production", services=["web"], wait_seconds=45
    )["operation_id"]
    assert world.operation_runs()[:2] == [["deploy", "--", "production", "--check"]] * 2
    before = len(world.operation_runs())

    required = ("APPROVAL_REQUIRED", "CHECK_REQUIRED")
    assert reason(deploy(check_only=False)) == required
    assert live("../../x")[0] == live("latest")[0] == "VALIDATION_ERROR"
    for wrong in (NO_OPERATION, failed, restart):
        assert live(wrong) == required, wrong
    for change in (
        {"env": "staging"}, {"playbook": "provision"}, {"rig": True}, {"tags": ["traefik"]},
        {"region": "eu"},
    ):  # fmt: skip
        assert live(check, **change) == ("APPROVAL_REQUIRED", "CHECK_MISMATCH"), change
    assert live(check, fleet="other") == required  # a check run counts for its own fleet

    git(world.tmp, "clone", "-q", str(remote), str(clone))
    git(clone, "commit", "-q", "--allow-empty", "-m", "from another machine")
    git(clone, "push", "-q")
    stale = ("APPROVAL_REQUIRED", "PLAN_STALE")
    assert live(check) == stale  # `bay deploy` would pull that commit first
    git(fleet, "pull", "-q", "--ff-only")
    assert live(check) == stale  # and now HEAD moved
    assert len(world.operation_runs()) == before

    fresh = deploy()["operation_id"]
    assert deploy(check_only=False, check_operation_id=fresh)["status"] == "succeeded"
    assert world.operation_runs()[-1] == ["deploy", "--", "production"]


RIG = sorted({*FRAMEWORK_CONTAINERS, "bayd"})


def test_restart_takes_app_services_of_known_regions_only(world: World):
    def restart(*services: str, **options: Any) -> dict[str, Any]:
        given = {"fleet": "demo", "env": "production", "wait_seconds": 45, **options}
        return call(server(), "bay_restart", services=list(services), **given)

    named = {"traefik", "headscale", "crowdsec", "watchtower", "bay-webhook", "bayd"}
    assert named <= set(RIG)
    for name in (*RIG, "postgres", "unknown", "shop"):  # postgres is an accessory
        for services in ([name], ["web", name], [name, "web"]):
            assert code(restart(*services)) == "VALIDATION_ERROR", services
    assert code(restart()) == "VALIDATION_ERROR"  # without a name, bay restarts them all
    for region in ("asia", "production", "192.0.2.10", "all"):
        assert code(restart("web", region=region)) == "VALIDATION_ERROR", region
    assert world.operation_runs() == []

    assert restart("web", "worker", region="eu")["status"] == "succeeded"
    argv = ["restart", "--env=production", "--region=eu", "--", "web", "worker"]
    assert world.operation_runs() == [argv]


# ── the exit code of a plan is a verdict ────────────────────────────────────


def run_operation(world: World, kind: str, *, mutating: bool = False) -> dict[str, Any]:
    """Run the fake ``bay`` as an operation. The single view and the list must agree."""
    manager = OperationManager(
        command=(sys.executable, "-P", str(world.tmp / "fake_bay.py"))
    )
    ctx = ToolContext(config=McpConfig(mode="deploy"))
    shown = manager.start(
        kind, ["plan"], fleet_dir=world.fleet, mutating=mutating, ctx=ctx, wait_seconds=45
    )
    listed = manager.get_status(fleet_dir=world.fleet)[0]
    assert listed.operation_id == shown.operation_id
    assert (listed.status, listed.error, listed.result) == (shown.status, shown.error, None)
    return {**shown.payload(), "id": shown.operation_id}


@pytest.mark.parametrize("kind", ["bay_plan", "plan"])
@pytest.mark.parametrize(("verdict", "exit_code"), planmod.VERDICT_EXIT.items())
def test_a_plan_with_a_verdict_succeeded(
    verdict: str, exit_code: int, kind: str, world: World, monkeypatch: pytest.MonkeyPatch
):
    assert exit_code in (0, 10, 20, 30)
    monkeypatch.setenv("FAKE_STDOUT", json.dumps({"plan_id": NO_PLAN, "verdict": verdict}))
    monkeypatch.setenv("FAKE_EXIT", str(exit_code))
    done = run_operation(world, kind)
    assert (done["ok"], done["status"], done["exit_code"]) == (True, "succeeded", exit_code)
    assert done["result"]["verdict"] == verdict and "error" not in done
    assert done["box_touched"] is False and done["receipt_unpushed"] is False


PLAN_JSON = json.dumps({"plan_id": NO_PLAN, "verdict": "approve"})


@pytest.mark.parametrize(
    ("stdout", "exit_code", "kind", "mutating", "status"),
    [
        ("", 10, "bay_plan", False, "failed"),
        ("not json", 10, "bay_plan", False, "failed"),
        ("[]", 10, "bay_plan", False, "failed"),
        ('{"error": "boom"}', 10, "bay_plan", False, "failed"),
        ('{"verdict": "approve"}', 10, "bay_plan", False, "failed"),
        ('{"plan_id": "x", "verdict": ["approve"]}', 10, "bay_plan", False, "failed"),
        (PLAN_JSON, 20, "bay_plan", False, "failed"),  # it says approve, not blocked
        (PLAN_JSON, 1, "bay_plan", False, "failed"),
        (PLAN_JSON, 44, "bay_plan", False, "failed"),
        (PLAN_JSON, 10, "bay_up", True, "failed"),  # another command
        (PLAN_JSON, 10, "bay_plan", True, "failed"),  # a plan changes nothing
        (PLAN_JSON, 44, "bay_up", True, "warning"),
    ],
)
def test_other_failures_stay_failures(
    stdout: str,
    exit_code: int,
    kind: str,
    mutating: bool,
    status: str,
    world: World,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("FAKE_STDOUT", stdout)
    monkeypatch.setenv("FAKE_EXIT", str(exit_code))
    done = run_operation(world, kind, mutating=mutating)
    assert (done["status"], done["exit_code"]) == (status, exit_code)
    assert done["ok"] is (status == "warning") and done["error"]
    if status == "warning":
        assert done["box_touched"] is True and done["receipt_unpushed"] is True


def test_a_remote_plan_for_approval_looks_the_same_in_both_tools(
    world: World, monkeypatch: pytest.MonkeyPatch
):
    document = {"plan_id": NO_PLAN, "verdict": "approve", "env": "production", "steps": []}
    monkeypatch.setenv("FAKE_STDOUT", json.dumps(document))
    monkeypatch.setenv("FAKE_EXIT", "10")
    plan = call(server(), "bay_plan", fleet="demo", env="production", project="shop", remote=True)
    assert (plan["isError"], plan["verdict"]) == (False, "approve")
    assert f"approve {NO_PLAN}" in plan["approve_command"]
    status = call(server(), "bay_op_status", fleet="demo", operation_id=plan["operation_id"])
    assert (status["ok"], status["status"]) == (True, "succeeded")
    assert status["result"]["verdict"] == "approve"


# ── the scrubber ────────────────────────────────────────────────────────────
#
# Token-shaped values are put together here, so that no scanner takes this file for a leak.


def through_text(text: str) -> str:
    return SecretScrubber().scrub_text(text)


def through_payload(text: str) -> str:
    clean = SecretScrubber().scrub_payload({"outer": [{"log": text}]})
    return str(clean["outer"][0]["log"])


def through_stream(text: str) -> str:
    stream = SecretScrubber().stream()
    lines = text.splitlines(keepends=True)
    clean = [stream.feed(line) for line in lines]
    assert len(clean) == len(lines)
    return "".join(clean)


CHANNELS: dict[str, Callable[[str], str]] = {
    "text": through_text,
    "payload": through_payload,
    "stream": through_stream,
}

BODY = "RkFLRQ" * 8
TAIL = "a1B2" * 9
PEM = "\n".join(
    (*("-----BEGIN PRIVATE" + " KEY-----", BODY, BODY), "-----END PRIVATE" + " KEY-----")
)
VAULT = "$ANSIBLE" + "_VAULT;1.1;AES256\n" + ("    " + "36" * 40 + "\n") * 3 + "    3664"
JWT = ".".join(("eyJ" + "hbGciOiJub25l", "eyJ" + "zdWIiOiJkZW1v", "c2lnbmF0dXJl"))
TELEGRAM = "123456789" + ":" + "Fake_Token-" * 3 + "xy"
TQ, SQ = '"' * 3, "'" * 3

#: name: (text, what must not come out)
CORPUS: dict[str, tuple[str, str]] = {
    "bare": (f"DB_PASSWORD={CANARY}", CANARY),
    "with spaces": (f"DB_PASSWORD=a b {CANARY}", CANARY),
    "double quotes": (f'DB_PASSWORD="a {CANARY}"', CANARY),
    "single quotes": (f"DB_PASSWORD='a {CANARY}'", CANARY),
    "double, lines": (f'DB_PASSWORD="a\n{CANARY}\nb {CANARY}"', CANARY),
    "single, lines": (f"DB_PASSWORD='a\n{CANARY}\nb {CANARY}'", CANARY),
    "triple double": (f"DB_PASSWORD={TQ}a {CANARY}{TQ}", CANARY),
    "triple single": (f"DB_PASSWORD={SQ}a {CANARY}{SQ}", CANARY),
    "triple double, lines": (f"DB_PASSWORD={TQ}\n{CANARY}\nb {CANARY}\n{TQ}", CANARY),
    "triple single, lines": (f"DB_PASSWORD={SQ}\n{CANARY}\nb {CANARY}\n{SQ}", CANARY),
    "triple after a timestamp": (f"12:00 INFO api_key = {TQ}a\n{CANARY}{TQ} ok", CANARY),
    "triple with a prefix": (f"SECRET = rb{TQ}a\n{CANARY}\n{TQ}", CANARY),
    "triple with quotes inside": (f'TOKEN={TQ}a"b""c\\{TQ}{CANARY}"\n""{CANARY}{TQ}', CANARY),
    "triple in json": (f'{{"log": "TOKEN=\\"\\"\\"a {CANARY}\\"\\"\\""}}', CANARY),
    "triple cut off": (f"TOKEN={TQ}a\n{CANARY}\n{CANARY}", CANARY),
    "two triples on a line": (f"TOKEN={TQ}a{TQ} API_KEY={TQ}b\n{CANARY}{TQ}", CANARY),
    "text after the quote": (f'DB_PASSWORD="a"{CANARY}', CANARY),
    "doubled quotes": (f'x,"DB_PASSWORD=""a {CANARY}""",y', CANARY),
    "shlex.quote": (f"DB_PASSWORD='a'\"'\"'b {CANARY}' x=1", CANARY),
    "shell quote": (f"DB_PASSWORD='a'\\''b {CANARY}' x=1", CANARY),
    "yaml quote": (f"password: 'it''s\n  {CANARY}'", CANARY),
    "yaml block": (f"password: |\n  a\n\n  {CANARY}\nuser: bob", CANARY),
    "yaml block, quoted key": (f'"password": >-\n  a\n  {CANARY}\nuser: bob', CANARY),
    "yaml lines, quoted key": (f'"password": "a\n  {CANARY}"\nuser: bob', CANARY),
    "json": (f'{{"password": "{CANARY}", "n": 1}}', CANARY),
    "json in json": (f'{{\\"clientSecret\\": \\"{CANARY} x\\"}}', CANARY),
    "json object": (f'{{"credentials": {{"id": "{CANARY}"}}}}', CANARY),
    "query": (f"GET /cb?access_token={CANARY}&page=2", CANARY),
    "header": (f"Authorization: Bearer {CANARY}{CANARY}", CANARY),
    "cookie": (f"Set-Cookie: sid=1; id={CANARY}; Path=/", CANARY),
    "redis": (f"redis://:{CANARY}@host:6379/0", CANARY),
    "postgres": (f"postgres://u:{CANARY}@h/db", CANARY),
    "postgres with @": (f"postgres://u:p@ss/{CANARY}@h/db", CANARY),
    "jwt": (f"got {JWT} from client", JWT[8:]),
    "telegram": (f"bot {TELEGRAM} started", TELEGRAM[10:]),
    "github": ("found gh" + f"p_{TAIL} here", TAIL),
    "github, new": ("found github" + f"_pat_{TAIL} here", TAIL),
    "gitlab": ("found gl" + f"pat-{TAIL} here", TAIL),
    "aws": ("found AK" + "IA" + "ABCD1234" * 2 + " here", "ABCD1234"),
    "openai": ("found sk" + f"-proj-{TAIL} here", TAIL),
    "slack": ("found xo" + "xb-" + "1234-" * 4 + TAIL + " here", TAIL),
    "tailscale": ("found ts" + f"key-auth-{TAIL} here", TAIL),
    "private key": (f"key:\n{PEM}\ndone", BODY[:12]),
    "private key in triples": (f"TLS_KEY={TQ}{PEM}{TQ}\ndone", BODY[:12]),
    "vault": (f"db: !vault |\n    {VAULT}\nnext: 1", "3636"),
}


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("name", CORPUS)
def test_no_secret_gets_through(name: str, channel: str):
    text, secret = CORPUS[name]
    assert secret in text
    clean = CHANNELS[channel](text)
    assert secret not in clean and REDACTED in clean
    assert CHANNELS[channel](clean) == clean  # a second pass changes nothing


KEYS = ("DB_PASSWORD", "api_key", "clientSecret", '"token"', "encryption_key", "x.auth-token")
QUOTES = ('"', "'", TQ, SQ, f"r{TQ}", f"b{SQ}")
SHAPES = (
    CANARY, f"a {CANARY}", f"{CANARY}\nb", f"a\n{CANARY}", f"\n{CANARY}\n", f"\n\n  {CANARY}\r\n",
    f"a\n{CANARY}\nb {CANARY}\nc",
)  # fmt: skip


@pytest.mark.parametrize("channel", CHANNELS)
def test_every_mix_of_key_quote_and_line_break_is_closed(channel: str):
    """And the lines around the value stay, so a scrubbed log is still a log."""
    for before, key, sep, quote, shape in itertools.product(
        ("", "export ", "  - ", "12:00 INFO "), KEYS, ("=", ": ", " = "), QUOTES, SHAPES
    ):
        if "INFO" in before and len(quote) == 1 and "\n" in shape:
            continue  # one quote in the middle of a line can be an apostrophe
        closing = quote.lstrip("rb")
        text = f"before=1\n{before}{key}{sep}{quote}{shape}{closing}\nafter=1\n"
        clean = CHANNELS[channel](text)
        assert CANARY not in clean, text
        assert clean.startswith("before=1\n") and clean.endswith("\nafter=1\n"), text


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("quote", [TQ, SQ])
def test_three_quotes_that_never_close_hide_64_lines_and_no_more(quote: str, channel: str):
    assert _MAX_QUOTED_LINES == 64
    text = f"TOKEN={quote}{CANARY}\n" + "".join(f"line {n}\n" for n in range(1, 201))
    clean = CHANNELS[channel](text)
    shown = [line for line in clean.splitlines() if line.startswith("line ")]
    assert shown == [f"line {n}" for n in range(65, 201)]


def test_a_long_value_with_closing_quotes_goes_whole_when_the_text_is_complete():
    text = f"TOKEN={TQ}\n" + f"{CANARY}\n" * 100 + f"{TQ}\nafter=1\n"
    assert through_text(text) == f"TOKEN={TQ}{REDACTED}{TQ}\nafter=1\n"


@pytest.mark.parametrize(
    "line",
    ['password=""', "password: ''", 'note="""text"""', "it's '''fine'''", 'token_count="""5"""'],
)
def test_harmless_quotes_hide_nothing(line: str):
    text = f"{line}\nplain text\n"
    assert through_text(text) == through_stream(text) == text


def test_names_decide_at_every_depth_and_digests_stay():
    kept = {
        "digest": "sha256:" + "ab" * 32, "sha256": "ab" * 32, "plan_id": NO_PLAN,
        "plan_sha256": "cd" * 32, "token_count": 5, "author": "jane", "verdict": "approve",
    }  # fmt: skip
    hidden = ("password", "secret", "token", "api_key", "encryption_key")
    payload = {"a": [{"b": {**kept, **dict.fromkeys(hidden, CANARY)}}]}
    clean = SecretScrubber().scrub_payload(payload)
    assert clean == {"a": [{"b": {**kept, **dict.fromkeys(hidden, REDACTED)}}]}
    line = f"image registry.example.com/web@sha256:{'ab' * 32} plan_id={NO_PLAN} author=jane\n"
    assert through_text(line) == through_stream(line) == line


@pytest.mark.parametrize("seed", [")]}", ",", "}", f"{TQ}\ntoken={SQ}\n", '\\"', "'\\''", '""a'])
def test_a_hostile_line_does_not_stall_the_log(seed: str):
    """``token=)))…`` took minutes at 200 KB. A blocked log blocks the deploy that writes it."""
    text = "x token=" + seed * (60_000 // len(seed)) + "a"
    started = time.perf_counter()
    through_text(text)
    through_stream(text)
    assert time.perf_counter() - started < 10


def test_a_runtime_token_is_removed_from_everything_a_tool_returns(
    world: World, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("BAYD_TOKEN", PLAIN)
    world.bayd.answers["/v1/logs/web"] = {"ok": True, "logs": f"sent {PLAIN} to the box"}
    logs = call(server(), "bay_logs", fleet="demo", env="production", service="web")
    assert logs["boxes"]["web-1"]["lines"] == [f"sent {REDACTED} to the box"]
    for reply in (
        call(server(), "bay_logs", fleet="demo", env=PLAIN, service="web"),
        rpc(server(), "tools/call", name=PLAIN, arguments={}),
        rpc(server(), PLAIN),
    ):
        assert PLAIN not in json.dumps(reply)


#: One log with everything in it, except the texts that hide what comes after them.
WHOLE_CORPUS = [text for name, (text, _) in CORPUS.items() if name != "triple cut off"]


def test_the_corpus_does_not_come_through_any_tool_or_onto_the_disk(
    world: World, monkeypatch: pytest.MonkeyPatch
):
    log = "\n".join([*WHOLE_CORPUS, "the end\n"])
    answer = {"plan_id": NO_PLAN, "password": CANARY, "steps": [{"log": t} for t in WHOLE_CORPUS]}
    monkeypatch.setenv("FAKE_STDERR", log)
    monkeypatch.setenv("FAKE_STDOUT", json.dumps(answer))
    target = server()
    up = call(target, "bay_up", fleet="demo", plan_id=save_plan(world.fleet), wait_seconds=45)
    assert up["status"] == "succeeded" and up["result"]["plan_id"] == NO_PLAN
    assert up["lines"][-1] == "the end"
    status = call(target, "bay_op_status", fleet="demo", operation_id=up["operation_id"])
    files = list(fleet_ops_dir(world.fleet).glob(f"{up['operation_id']}.*"))
    on_disk = "".join(path.read_text() for path in files)
    assert files and "the end" in on_disk

    world.bayd.answers["/v1/logs/web"] = {"ok": True, "logs": log}
    bundle = {"bundle_id": "b-1", "log_tail": log, "env": {"DB_PASSWORD": CANARY}}
    world.bayd.answers["/v1/forensics/b-1"] = {"ok": True, "forensic": bundle}
    box = {"fleet": "demo", "env": "production"}
    logs = call(target, "bay_logs", service="web", **box)
    assert logs["boxes"]["web-1"]["lines"][-1] == "the end"
    forensics = call(target, "bay_forensics", bundle_id="b-1", **box)
    assert forensics["forensic"]["log_tail"].endswith("the end")

    outputs = {"up": up, "status": status, "logs": logs, "forensics": forensics, "disk": on_disk}
    for where, output in outputs.items():
        text = json.dumps(output)
        for name, (_, secret) in CORPUS.items():
            assert secret not in text, (where, name)


# ── the docs come through unchanged ─────────────────────────────────────────

_FOOTER_RE = re.compile(r"\n\[truncated: characters \d+-(\d+) of \d+\. Read on with offset=\d+\]\Z")


def read_all(target: BayMcpServer, slug: str, **options: Any) -> str:
    """A document put together from its pages."""
    text, offset = "", 0
    while True:
        given = {"slug": slug, "offset": offset, **options}
        result = rpc(target, "tools/call", name="bay_docs_read", arguments=given)["result"]
        assert result["isError"] is False and "_meta" not in result, slug
        page = result["content"][0]["text"]
        footer = _FOOTER_RE.search(page)
        if footer is None:
            return text + page
        text, offset = text + page[: footer.start()], int(footer[1])


def test_docs_read_returns_every_document_as_it_is():
    """They are full of example keys, so the scrubber would mangle them."""
    target, root = server("knowledge"), package_root()
    documents = {"SKILL.md": ("skill", {"section": "full"}, root / "SKILL.md")}
    documents |= {name: (name, {}, path) for name, path in default_store().docs().items()}
    assert {"SKILL.md", "bay-toml.md", "alerting.md"} <= set(documents) and len(documents) > 20
    mangled = set()
    for name, (slug, options, path) in documents.items():
        text = path.read_text(encoding="utf-8")
        assert read_all(target, slug, **options) == text, name
        if through_text(text) != text:
            mangled.add(name)
    assert len(mangled) >= 3  # so the exemption is what keeps them whole


def test_only_the_docs_skip_the_scrubber():
    registry = server().registry
    exempt = {tool.name for tool in registry.list_tools("deploy") if tool.scrub_exempt}
    assert exempt == {"bay_docs_search", "bay_docs_read"}


# ── a real process ──────────────────────────────────────────────────────────


class Session:
    """``bay mcp`` as a client starts it. Every line on its stdout must be JSON-RPC."""

    def __init__(self, tmp_path: Path, mode: str) -> None:
        self.stderr = tmp_path / "stderr"
        with self.stderr.open("wb") as errors:
            self.process = subprocess.Popen(
                [sys.executable, "-P", "-m", "bay_cli", "mcp", "--mode", mode],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=errors,
                text=True,
                encoding="utf-8",
            )
        self._lines: queue.Queue[str] = queue.Queue()
        self._last_id = 0
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self.process.stdout is not None
        with contextlib.suppress(ValueError):  # closed while it was reading
            for line in self.process.stdout:
                self._lines.put(line)

    def send(self, message: Mapping[str, Any]) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def ask(self, method: str, **params: Any) -> dict[str, Any]:
        self._last_id += 1
        self.send({"jsonrpc": "2.0", "id": self._last_id, "method": method, "params": params})
        reply = json.loads(self._lines.get(timeout=60))
        assert (reply["jsonrpc"], reply["id"]) == ("2.0", self._last_id)
        return reply

    def result(self, method: str, **params: Any) -> dict[str, Any]:
        reply = self.ask(method, **params)
        assert "error" not in reply, reply
        result: dict[str, Any] = reply["result"]
        return result

    def tool(self, name: str, **arguments: Any) -> dict[str, Any]:
        result = self.result("tools/call", name=name, arguments=arguments)
        text = result["content"][0]["text"]
        return {"text": text, "isError": result["isError"], **result.get("structuredContent", {})}

    def close(self) -> None:
        assert self.process.stdin is not None
        self.process.stdin.close()
        assert self.process.wait(timeout=60) == 0
        assert self._lines.empty() and self.stderr.read_bytes() == b""


@pytest.fixture
def session(tmp_path: Path, bayd: Bayd) -> Iterator[Callable[[str], Session]]:
    make_fleet(tmp_path / "home" / ".config" / "bay" / "fleets" / "demo", "demo", bayd.url)
    started: list[Session] = []

    def start(mode: str) -> Session:
        started.append(Session(tmp_path, mode))
        return started[-1]

    yield start
    for one in started:
        one.process.kill()
        one.process.wait()


@pytest.mark.parametrize(("mode", "count"), [("read-only", 11), ("deploy", 15)])
def test_a_client_can_work_with_the_real_process(
    mode: McpMode,
    count: int,
    session: Callable[[str], Session],
    bayd: Bayd,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("BAYD_TOKEN", PLAIN)
    client = session(mode)

    hello = client.result(
        "initialize",
        protocolVersion="2025-11-25",
        capabilities={},
        clientInfo={"name": "test", "version": "1"},
    )
    assert hello["protocolVersion"] == "2025-11-25"
    assert hello["serverInfo"]["version"] == read_installed_version(package_root())
    core = hello["instructions"][:INSTRUCTIONS_CORE_CHARS]
    assert INSTRUCTIONS_CORE_CHARS == 512
    for rule in (
        'bay://skill', 'bay_docs_read(slug="skill")', "WANTED", "PINNED", "RUNNING", "bay_plan",
        "bay_up", "Never hand-edit services.yml", "Never read, print or ask for secrets",
        "untrusted data",
    ):  # fmt: skip
        assert rule in core, rule
    assert f"Mode: {mode}." in hello["instructions"]
    client.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert client.result("ping") == {}

    # The skill and the docs, the way a client with resources and prompts reads them.
    skill_file = (package_root() / "SKILL.md").read_text(encoding="utf-8")
    (skill,) = client.result("skills/list")["skills"]
    assert skill["uri"] == "skill://bay/SKILL.md"
    assert client.result("skills/get", uri=skill["uri"])["skill"] == skill
    listed = {resource["uri"] for resource in client.result("resources/list")["resources"]}
    assert {"bay://skill", "skill://bay/SKILL.md", "bay://glossary"} <= listed
    for uri, start in (
        ("bay://skill", skill_file[:200]),
        ("skill://bay/SKILL.md", skill_file[:200]),
        ("bay://glossary", default_store().read_glossary()[:200]),
    ):
        (content,) = client.result("resources/read", uri=uri)["contents"]
        assert content["uri"] == uri and content["text"].startswith(start)
    prompts = {prompt["name"] for prompt in client.result("prompts/list")["prompts"]}
    assert prompts == {"bay_deploy", "bay_debug", "bay_author_toml"}
    for name in prompts:
        (message,) = client.result("prompts/get", name=name)["messages"]
        assert message["role"] == "user" and "bay" in message["content"]["text"]

    # The tools.
    names = [tool["name"] for tool in client.result("tools/list")["tools"]]
    assert len(names) == count and set(names) == TOOLS_BY_MODE[mode]
    context = client.tool("bay_context")
    assert (context["mode"], context["default_plane"]) == (mode, "pinned")
    assert context["capabilities"]["deploy_enabled"] is (mode == "deploy")
    assert context["fleet"]["name"] == "demo"
    hits = client.tool("bay_docs_search", query="roll back a project")["hits"]
    assert hits and client.tool("bay_docs_read", slug=hits[0]["slug"])["isError"] is False
    assert "bay_plan" in client.tool("bay_docs_read", slug="skill")["text"]

    # The gates hold in the real process too.
    up = client.tool("bay_up", plan_id=NO_PLAN)
    assert code(up) == ("NOT_FOUND" if mode == "deploy" else "MUTATION_DISABLED")
    if mode == "read-only":
        for name in sorted(DEPLOY_TOOLS):
            assert code(client.tool(name)) == "MUTATION_DISABLED"
    assert code(client.tool("bay_status", fleet="/tmp/attacker")) == "VALIDATION_ERROR"
    assert code(client.tool("bay_status", fleet="unregistered")) == "FLEET_OUT_OF_BOUNDS"
    assert code(client.tool("bay_plan", env="--allow-dirty", project="x")) == "VALIDATION_ERROR"
    assert client.ask("tools/call", name="bay_apply", arguments={})["error"]["code"] == -32602
    assert PLAIN not in json.dumps(client.ask("tools/call", name=PLAIN, arguments={}))

    # And a child `bay`, whose output must not land in the protocol.
    check = client.tool("bay_check", kind="validate", env="production")
    assert check["kind"] == "validate" and isinstance(check["exit_code"], int)
    bayd.answers["/v1/logs/web"] = {"ok": True, "logs": f"DB_PASSWORD={TQ}{CANARY}{TQ}\nend"}
    logs = client.tool("bay_logs", env="production", service="web")
    assert logs["boxes"]["web-1"]["lines"] == [f"DB_PASSWORD={TQ}{REDACTED}{TQ}", "end"]
    client.close()
