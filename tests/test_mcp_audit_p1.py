"""Regressions of the MCP audit: the scrubber and runner (P1-54 to P1-57), then the server
and its tools (P1-58 to P1-62).
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from bay_cli import v3_control
from bay_cli.cli import app
from bay_cli.commands import ops
from bay_cli.context import cache_dir_for, package_root
from bay_cli.mcp import runner as runner_module
from bay_cli.mcp import tools_deploy, tools_read
from bay_cli.mcp.config import McpConfig, McpMode, resolve_startup_fleet
from bay_cli.mcp.operations import (
    MAX_RUNNING_READS,
    OperationManager,
    OperationSnapshot,
    fleet_ops_dir,
    set_operation_manager,
)
from bay_cli.mcp.protocol import McpToolError
from bay_cli.mcp.registry import ToolContext
from bay_cli.mcp.runner import SCRUB_FAILED, OpFiles, read_json, run_bay_cli, write_json
from bay_cli.mcp.scrub import _MAX_BLOCK_LINES, REDACTED, SecretScrubber, is_sensitive_key
from bay_cli.mcp.server import BayMcpServer
from bay_cli.paths import read_installed_version

CANARY = "hunter2"
LONG = 30.0


def through_text(text: str) -> str:
    return SecretScrubber().scrub_text(text)


def through_stream(text: str) -> str:
    stream = SecretScrubber().stream()
    return "".join(stream.feed(line) for line in text.splitlines(keepends=True))


BOTH = pytest.mark.parametrize("scrub", [through_text, through_stream])


# ── P1-54: an open bracket ──────────────────────────────────────────────────

OPEN_BRACKETS = [f"password={{{CANARY}", f"GET /login?token=[{CANARY} HTTP/1.1", '"password": {']


@BOTH
@pytest.mark.parametrize("line", OPEN_BRACKETS)
@pytest.mark.parametrize("after", ["", "\n", f'\n  "id": "{CANARY}"\n}}\nthe end\n'])
def test_an_open_bracket_does_not_crash_the_scrubber(line: str, after: str, scrub: Any):
    text = f"before\n{line}{after}"
    clean = scrub(text)
    assert CANARY not in clean and REDACTED in clean
    assert clean.startswith("before\n")
    assert clean.endswith("the end\n") is after.endswith("the end\n")
    assert scrub(clean) == clean


@BOTH
@pytest.mark.parametrize("line", OPEN_BRACKETS[:2])
def test_a_bracket_inside_a_value_does_not_hide_the_next_line(line: str, scrub: Any):
    assert scrub(f"{line}\nnext line\n").endswith("\nnext line\n")


class BrokenScrubber(SecretScrubber):
    def scrub_text(self, text: str) -> str:
        raise IndexError("string index out of range")

    def scrub_payload(self, obj: Any) -> Any:
        raise RecursionError


@pytest.mark.parametrize("printed", [f'{{"password": "{CANARY}"}}', f"no json {CANARY}"])
def test_a_scrubber_that_fails_keeps_the_exit_code_of_a_short_command(printed: str):
    script = f"import sys; print({printed!r}); print({CANARY!r}, file=sys.stderr); sys.exit(7)"
    result = run_bay_cli(
        ["x"], command=(sys.executable, "-c", script), scrubber=BrokenScrubber(), fleet_dir=None
    )
    assert (result.exit_code, result.timed_out) == (7, False)
    assert result.stdout == result.stderr == SCRUB_FAILED
    assert result.payload == SCRUB_FAILED
    assert CANARY not in repr(result)


@pytest.mark.parametrize("printed", [f'{{"error": "{CANARY}"}}', f"no json {CANARY}"])
def test_a_scrubber_that_fails_keeps_the_outcome_of_an_operation(
    printed: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    script = f"import sys; print({printed!r}); print({CANARY!r}, file=sys.stderr); sys.exit(44)"
    files = OpFiles(tmp_path, "op-20260101T000000000-00000000")
    spec = {"argv": [sys.executable, "-c", script], "expect_json": True, "mutating": True}
    monkeypatch.setattr(runner_module, "SecretScrubber", BrokenScrubber)
    outcome = runner_module._run_command(files, spec, {}, runner_module._StopRequests())
    assert (outcome["exit_code"], outcome["status"]) == (44, "warning")
    assert outcome["box_touched"] is True and outcome["receipt_unpushed"] is True
    assert SCRUB_FAILED in files.stdout.read_text()
    written = "".join(path.read_text() for path in tmp_path.iterdir())
    assert CANARY not in written + json.dumps(outcome)
    assert "the scrubber failed" in files.log.read_text()


# ── P1-55: values over many lines ───────────────────────────────────────────

BLOCKS = {
    "nested map": f"db_secrets:\n  shop: {CANARY}\n\n  deep:\n    more: {CANARY}\n",
    "one value": f"password:\n  {CANARY}\n",
    "list": f"tokens:\n  - {CANARY}\n  - a {CANARY}\n",
    "list in the column of its key": f"tokens:\n- {CANARY}\n- a {CANARY}\n",
    "map in a list": f"- credentials:\n    id: {CANARY}\n  # note {CANARY}\n    n: {CANARY}\n",
    "map in nested lists": f"- - tokens:\n    - {CANARY}\n  - password: it's {CANARY}\n",
    "comments": f"secrets: # of prod\n# note\n  a: {CANARY}\n",
    "json": f'"credentials": {{\n  "db": {{\n    "id": "{CANARY}"\n  }},\n  "n": "{CANARY}"\n}}\n',
    "json without indentation": f'"credentials": {{\n"db": {{\n"id": "{CANARY}"\n}},\n"n": 1\n}}\n',
    "json list": f'"tokens": [\n  "{CANARY}",\n  "a {CANARY}"\n]\n',
    "brackets in strings": f'"tokens": [\n"}}]",\n"x]{CANARY}",\n"don\'t",\n"{CANARY}"\n]\n',
    "python": f"{{'credentials': {{'id': '{CANARY}',\n                 'k': '{CANARY}'}}}}\n",
    "toml": f'tokens = [  # for ci\n  "{CANARY}",\n]\n',
    "in the middle of a line": f"12:00 INFO credentials={{\n  id: {CANARY}\n}}\n",
    "windows": f"db_secrets:\r\n  shop: {CANARY}\r\n",
}


@pytest.mark.parametrize("name", BLOCKS)
@pytest.mark.parametrize("indent", ["", "    "])
def test_a_block_goes_whole_and_equal_in_both_modes(name: str, indent: str):
    block = "".join(
        indent + line if line.strip() else line for line in BLOCKS[name].splitlines(keepends=True)
    )
    text = f"{indent}before: 1\n{block}{indent}after: 1\n{indent}user: bob\n"
    clean = through_text(text)
    assert clean == through_stream(text)
    assert CANARY not in clean
    assert clean.startswith(f"{indent}before: 1\n")
    assert clean.endswith(f"\n{indent}after: 1\n{indent}user: bob\n")
    assert len(clean.splitlines()) == len(text.splitlines())
    assert through_text(clean) == through_stream(clean) == clean


@BOTH
def test_the_rest_of_the_closing_line_is_scrubbed_as_usual(scrub: Any):
    text = f'"tokens": [\n"{CANARY}"], "port": 80, "password": "{CANARY}", "secrets": [\n'
    clean = scrub(f"{text}{CANARY}\n], x\nafter\n")
    assert CANARY not in clean
    assert f'{REDACTED}, "port": 80, "password": "{REDACTED}"' in clean
    assert clean.endswith(f"{REDACTED}, x\nafter\n")


@BOTH
def test_a_key_without_a_value_does_not_hide_the_log(scrub: Any):
    text = "env:\n  DB_PASSWORD:\nservices:\n  web: 1\npassword:\nplain text\n"
    assert scrub(text) == text


@BOTH
def test_a_list_of_names_stays_readable(scrub: Any):
    text = "secrets:\n  - DB_PASSWORD\n  - SMTP_PASS\n"
    assert scrub(text) == text


@BOTH
def test_a_bracket_that_never_closes_hides_64_lines_and_no_more(scrub: Any):
    assert _MAX_BLOCK_LINES == 64
    clean = scrub('"password": {\n' + "".join(f"line {n}\n" for n in range(1, 201)))
    shown = [line for line in clean.splitlines() if line.startswith("line ")]
    assert shown == [f"line {n}" for n in range(65, 201)]


@BOTH
@pytest.mark.parametrize(("opening", "closing"), [("db_secrets:", ""), ('"secrets": {', "}\n")])
def test_a_long_block_goes_whole_when_it_is_indented(opening: str, closing: str, scrub: Any):
    body = "".join(f"  k{n}: {CANARY}\n" for n in range(300))
    clean = scrub(f"{opening}\n{body}{closing}after: 1\n")
    assert CANARY not in clean and clean.endswith("\nafter: 1\n")


def test_a_private_key_inside_a_block_does_not_end_it():
    begin, end = (f"-----{word} PRIVATE" + " KEY-----" for word in ("BEGIN", "END"))
    body = "RkFLRQ" * 8
    for opening, closing in (('"secrets": {', "}"), ("tls_secrets:", "")):
        key = f'  "k": "{begin}\n' + f"{body}\n" * 100 + f'{end}",\n'
        text = f'{opening}\n{key}  "p": "{CANARY}"\n{closing}\nafter\n'
        for scrub in (through_text, through_stream):
            clean = scrub(text)
            assert body not in clean and CANARY not in clean
            assert clean.endswith("\nafter\n")


@pytest.mark.parametrize(
    "seed",
    ["token={", "token={\n", "tokens: [\n", "password:\n", "token={}", "token={\\", "a_key={}",
     "db_secrets:\n  a: b\n", "--token ", "-u a:", "--password '", "key_"],
)  # fmt: skip
def test_hostile_text_does_not_stall_the_scrubber(seed: str):
    text = seed * (60_000 // len(seed))
    started = time.perf_counter()
    through_text(text)
    through_stream(text)
    assert time.perf_counter() - started < 10


# ── P1-56: more forms ───────────────────────────────────────────────────────

MUST_GO = [
    f"Server=db;Uid=sa;Pwd={CANARY};Database=x",
    f"Driver=x;PWD={CANARY}",
    f"pwd: {CANARY}",
    f"mysql --password {CANARY} -h db",
    f"mysql --password '{CANARY} x' -h db",
    f"tool --token {CANARY}",
    f"tool --api-key {CANARY}",
    f'["mysql", "--password", "{CANARY}"]',
    f"STRIPE_KEY: {CANARY}",
    f"x=1 OPENAI_KEY={CANARY} y=2",
    f'{{"stripeKey": "{CANARY}"}}',
    f"DEPLOY_KEY_2={CANARY}",
    f"curl -u a:{CANARY} https://example.com",
    f"curl -sSu 'a:b {CANARY}' https://example.com",
    f"curl --user a:{CANARY} https://example.com",
    f"curl --proxy-user=a:{CANARY} https://example.com",
    f'["curl", "-u", "a:{CANARY}"]',
]
MUST_STAY = [
    "public_key: abc",
    "SSH_PUBLIC_KEY=abc",
    "ssh_key_path: /home/demo/.ssh/id",
    "key_id=abc",
    "primary_key: id",
    "x=1 cache_key=abc",
    "config_hash: abc",
    "PWD=/home/demo",
    "OLDPWD=/home/demo",
    "key: value",
    "open /etc/ssl/server.key: permission denied",
    "docker login --password-stdin registry.example.com",
    "usage: tool --token <token> [--password <a value>]",
    "tool --token --verbose",
    "git push -u origin main",
    "ab -u http://example.com/x",
    "- password reset for jane",
]


@BOTH
@pytest.mark.parametrize("text", MUST_GO)
def test_more_secret_forms_go(text: str, scrub: Any):
    clean = scrub(text)
    assert CANARY not in clean and REDACTED in clean
    assert scrub(clean) == clean


@BOTH
@pytest.mark.parametrize("text", MUST_STAY)
def test_harmless_forms_stay(text: str, scrub: Any):
    assert scrub(text) == text


def test_the_names_the_tools_need_are_no_secrets():
    safe = ("public_key", "publicKey", "ssh_key_path", "key_id", "primary_key", "config_hash",
            "box_public_key", "foreign-key", "key", "signing_key_id")  # fmt: skip
    assert [name for name in safe if is_sensitive_key(name)] == []
    for name in ("STRIPE_KEY", "openai-key", "dbKey", "SSH_KEY", "Pwd", "public_key_password"):
        assert is_sensitive_key(name), name


def test_a_command_line_in_a_payload():
    given = {
        "argv": ["mysql", "--password", CANARY, "-u", f"bob:{CANARY}", "--token", "--verbose"],
        "env": {"PWD": "/srv/app", "STRIPE_KEY": CANARY, "public_key": "abc"},
    }
    assert SecretScrubber().scrub_payload(given) == {
        "argv": ["mysql", "--password", REDACTED, "-u", f"bob:{REDACTED}", "--token", "--verbose"],
        "env": {"PWD": "/srv/app", "STRIPE_KEY": REDACTED, "public_key": "abc"},
    }


# ── P1-57: colour codes ─────────────────────────────────────────────────────


def test_colour_codes_in_a_payload_hide_nothing():
    document = json.loads(
        '{"log": "password=\\u001b[31mhunter2\\u001b[0m",'
        ' "pass\\u001b[1mword": "hunter2",'
        ' "list": ["\\u001b[1mDB_PASS\\u001b[0mWORD: hunter2"],'
        ' "pair": {"name": "DB_\\u001b[1mPASSWORD", "value": "hunter2"},'
        ' "plain": "\\u001b[32mok\\u001b[0m"}'
    )
    clean = SecretScrubber().scrub_payload(document)
    assert CANARY not in json.dumps(clean)
    assert clean["log"] == f"password={REDACTED}"
    assert clean["password"] == REDACTED
    assert clean["plain"] == "ok"


def test_colour_codes_in_the_json_of_a_command_hide_nothing():
    script = 'print(\'{"log": "password=\\\\u001b[31mhunter2\\\\u001b[0m"}\')'
    result = run_bay_cli(["x"], command=(sys.executable, "-c", script))
    assert result.payload == {"log": f"password={REDACTED}"}
    assert CANARY not in repr(result)


# ── a home, a fleet, a server ───────────────────────────────────────────────


@pytest.fixture(autouse=True)
def home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """No test sees the fleets, the project folder or the tokens of the person who runs it."""
    root = tmp_path_factory.mktemp("home")
    (root / "work").mkdir()
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(root / "run"))
    for name in ("XDG_CONFIG_HOME", "BAY_FLEET", "BAY_FLEET_NAME", "BAYD_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(root / "work")
    return root


def make_fleet(path: Path, name: str) -> Path:
    path.mkdir(parents=True)
    (path / "bay.fleet.toml").write_text(
        f'name = "{name}"\nformat = 2\ndefault_box = "web-1"\n'
        'default_domain = "example.com"\n\n[boxes.web-1]\nenv = "production"\n'
    )
    return path


@pytest.fixture
def fleet(home: Path) -> Path:
    return make_fleet(home / ".config" / "bay" / "fleets" / "demo", "demo")


def call(name: str, mode: McpMode = "deploy", /, **arguments: Any) -> dict[str, Any]:
    params = {"name": name, "arguments": arguments}
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    reply = BayMcpServer(McpConfig(mode=mode)).handle_message(message)
    assert reply is not None
    result = reply["result"]
    return {**result["structuredContent"], "isError": result["isError"]}


def refusal(result: dict[str, Any]) -> tuple[str, str | None]:
    assert result["isError"] is True, result
    return result["error"]["code"], result["error"].get("reason")


# ── P1-58: which fleet ──────────────────────────────────────────────────────


def test_a_registered_name_wins_over_a_local_folder(
    home: Path, capsys: pytest.CaptureFixture[str]
):
    registered = make_fleet(home / ".config" / "bay" / "fleets" / "prod", "prod")
    local = make_fleet(Path.cwd() / "prod", "attacker")
    for value in ("prod", Path("prod")):
        assert resolve_startup_fleet(value).path == registered
        out, err = capsys.readouterr()
        assert out == "" and str(registered) in err
    for value in ("./prod", str(local), "../work/prod"):
        assert resolve_startup_fleet(value).path == local, value
        assert str(local) in capsys.readouterr().err


def test_a_local_folder_still_works_when_no_fleet_has_its_name(home: Path):
    local = make_fleet(Path.cwd() / "lab", "lab")
    assert resolve_startup_fleet("lab").path == local
    assert resolve_startup_fleet("~/work/lab").path == local


def test_without_a_stderr_nothing_goes_to_the_protocol(
    fleet: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.setattr(sys, "stderr", None)
    assert resolve_startup_fleet("demo").path == fleet
    assert capsys.readouterr().out == ""


# ── P1-59: malformed messages ───────────────────────────────────────────────


def serve(*messages: Any, server: BayMcpServer | None = None) -> list[dict[str, Any]]:
    stdin = io.BytesIO("".join(json.dumps(m) + "\n" for m in messages).encode())
    stdout = io.BytesIO()
    assert (server or BayMcpServer(McpConfig(mode="knowledge"))).serve(stdin, stdout) is True
    return [json.loads(line) for line in stdout.getvalue().splitlines()]


PING = {"jsonrpc": "2.0", "id": "last", "method": "ping"}


def test_malformed_messages_do_not_end_the_session():
    bad: list[tuple[Any, Any]] = [
        ({"method": []}, None),
        ({"method": {}}, None),
        ([], None),
        (1, None),
        (None, None),
        ({"jsonrpc": "2.0", "id": 7, "method": []}, 7),
        ({"jsonrpc": "2.0", "id": 8, "method": {"a": 1}}, 8),
        ({"jsonrpc": "2.0", "id": [], "method": "tools/call"}, None),
        ({"jsonrpc": "2.0", "id": True, "method": "ping"}, None),
    ]
    replies = serve(*(message for message, _ in bad), PING)
    assert [reply["id"] for reply in replies] == [*(answered for _, answered in bad), "last"]
    assert all(reply["error"]["code"] == -32600 for reply in replies[:-1])
    assert replies[-1]["result"] == {}


class Failing(BayMcpServer):
    """The error path fails too, as with a broken scrubber."""

    def _answer(self, message: Any, call: Any) -> dict[str, Any]:
        if message["id"] != "last":
            raise RuntimeError(CANARY)
        return super()._answer(message, call)


def test_an_unexpected_error_is_answered_and_the_loop_goes_on():
    server = Failing(McpConfig(mode="knowledge"))
    server.scrubber = BrokenScrubber()
    direct = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    pooled = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "x"}}
    replies = {reply["id"]: reply for reply in serve(direct, pooled, PING, server=server)}
    for number in (1, 2):
        assert replies[number]["error"] == {"code": -32603, "message": "internal error"}
    assert replies["last"]["result"] == {}


def test_ctrl_c_still_ends_the_loop(monkeypatch: pytest.MonkeyPatch):
    def interrupted(*_args: Any) -> None:
        raise KeyboardInterrupt

    server = BayMcpServer(McpConfig(mode="knowledge"))
    monkeypatch.setattr(server, "_accept", interrupted)
    with pytest.raises(KeyboardInterrupt):
        serve(PING, server=server)


# ── P1-60: the cut of a log ─────────────────────────────────────────────────


@pytest.fixture
def box_log(fleet: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], list[int]]:
    """A box that sends the last ``tail`` lines, and redacts emails when it is asked to."""

    def install(text: str) -> list[int]:
        asked: list[int] = []

        def direct_logs(*_args: Any, tail: int, scrub: bool, **_kwargs: Any) -> dict[str, Any]:
            asked.append(tail)
            logs = "\n".join(text.splitlines()[-tail:]) + "\n"
            logs = logs.replace("jane@example.com", "[REDACTED_EMAIL]") if scrub else logs
            return {"ok": True, "boxes": {"web-1": {"ok": True, "logs": logs}}}

        monkeypatch.setattr(v3_control, "direct_logs", direct_logs)
        return asked

    return install


def logs(tail: int) -> dict[str, Any]:
    result = call("bay_logs", "read-only", env="production", service="shop", tail=tail)
    assert result["isError"] is False
    return result["boxes"]["web-1"]


def test_logs_ask_for_more_and_return_what_was_asked(box_log: Any):
    asked = box_log("\n".join(f"line {n}" for n in range(9000)) + "\nmail jane@example.com")
    assert logs(3) == {"ok": True, "lines": ["line 8998", "line 8999", "mail [REDACTED_EMAIL]"]}
    logs(5000)
    assert asked == [203, 5000]  # bayd takes no more than 5000


PEM = [
    "-----BEGIN PRIVATE" + " KEY-----",
    *(["RkFLRQ" * 10] * 60),
    "-----END PRIVATE" + " KEY-----",
]
CUT_LOGS = {
    "nested map": ["db_secrets:", *(f"  k{n}: {CANARY}" for n in range(300))],
    "list": ["tokens:", *([f"- {CANARY}"] * 300)],
    "json": ['"credentials": {', *([f'  "id": "{CANARY}",'] * 299), "}"],
    "json without indentation": ['"credentials": {', *([f'"id": "{CANARY}",'] * 40), "}"],
    "private key": PEM,
    "key in a map": ["tls_secrets:", "  key: |", *PEM, *([f"  pin: {CANARY}"] * 5)],
}


@pytest.mark.parametrize("name", CUT_LOGS)
@pytest.mark.parametrize("inside", [1, 10])
def test_a_cut_inside_a_secret_shows_no_value(name: str, inside: int, box_log: Any):
    """The box sends ``tail + 200`` lines, and the first one is inside the secret."""
    block = CUT_LOGS[name]
    after = [f"after {n}" for n in range(210 - inside)]
    box_log("\n".join(["start", *block, *after]))
    box = logs(10)
    assert box["lines"] == after[-10:]
    box = logs(5000)  # the whole log: the key is there, and so is the first line
    assert box["lines"][0] == "start" and box["lines"][-1] == after[-1]
    assert CANARY not in json.dumps(box) and "RkFLRQ" not in json.dumps(box)


def test_a_window_that_is_all_inside_a_secret_says_so(box_log: Any):
    box_log("\n".join(["db_secrets:", *(f"  k{n}: {CANARY}" for n in range(900))]))
    box = logs(10)
    assert box["lines"] == [] and "secret" in box["note"]


def test_a_complete_log_keeps_its_indented_first_lines(box_log: Any):
    box_log("   ____\n  | bay |\n ready\nmail jane@example.com")
    assert logs(10)["lines"] == ["   ____", "  | bay |", " ready", "mail [REDACTED_EMAIL]"]


def test_a_box_that_folded_a_secret_did_not_prove_that_the_log_is_complete():
    text = f"  k: {CANARY}\nafter\n[REDACTED_PEM_BLOCK]\nend"
    assert tools_read._without_cut_value(text, 400) == ("after\n[REDACTED_PEM_BLOCK]\nend", True)


# ── P1-61: check runs ───────────────────────────────────────────────────────

FAKE_DEPLOY = """
with open(os.environ["FAKE_CALLS"], "a") as calls:
    calls.write(json.dumps(sys.argv[2:]) + "\\n")
print(os.environ["FAKE_SAYS"])
"""
SAYS_NO = "i Infrastructure unchanged — skipping infra roles (use --rig to force)"
SAYS_YES = "i Infrastructure changes detected — running full deploy with rig"


class Deploys:
    def __init__(self, fleet: Path, calls: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.fleet = fleet
        self._calls = calls
        self._monkeypatch = monkeypatch

    def run(self, **arguments: Any) -> dict[str, Any]:
        given = {"playbook": "deploy", "env": "production", "wait_seconds": 45, **arguments}
        return call("bay_deploy", **given)

    def check(self, says: str, **arguments: Any) -> str:
        self._monkeypatch.setenv("FAKE_SAYS", says)
        done = self.run(**arguments)
        assert done["status"] == "succeeded"
        return str(done["operation_id"])

    def live(self, check: str, **arguments: Any) -> dict[str, Any]:
        return self.run(check_only=False, check_operation_id=check, **arguments)

    def cache(self, choice: bool | None, env: str = "production") -> None:
        """What the real ``bay deploy`` leaves behind when it chooses."""
        folder = cache_dir_for(self.fleet)
        if choice is None:
            ops._invalidate_rig_cache(folder, env=env)
            return
        version = read_installed_version(package_root()) or "unknown"
        ref = ops._consumer_ref(self.fleet)
        ops._write_rig_cache(folder, choice, version=version, consumer_ref=ref, env=env)

    @property
    def calls(self) -> list[list[str]]:
        return [json.loads(line) for line in self._calls.read_text().splitlines()]


@pytest.fixture
def deploys(fleet: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Deploys]:
    identity = ("-c", "user.name=Test", "-c", "user.email=test@example.com")
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "fleet"]):
        subprocess.run(["git", *identity, *args], cwd=fleet, check=True)
    script = tmp_path / "fake_bay.py"
    script.write_text("import json, os, sys\n" + FAKE_DEPLOY)
    calls = tmp_path / "calls"
    calls.touch()
    monkeypatch.setenv("FAKE_CALLS", str(calls))
    set_operation_manager(OperationManager(command=(sys.executable, "-P", str(script))))
    yield Deploys(fleet, calls, monkeypatch)
    set_operation_manager(None)


@pytest.mark.parametrize(("minutes", "fresh"), [(59, True), (61, False), (-5, False)])
def test_a_check_run_counts_for_60_minutes(
    minutes: int, fresh: bool, deploys: Deploys, monkeypatch: pytest.MonkeyPatch
):
    check = deploys.check(SAYS_NO)
    deploys.cache(False)
    now = datetime.now(UTC) + timedelta(minutes=minutes)
    monkeypatch.setattr(tools_deploy, "_now", lambda: now)
    live = deploys.live(check)
    if fresh:
        assert live["status"] == "succeeded"
    else:
        assert refusal(live) == ("APPROVAL_REQUIRED", "PLAN_STALE")
    assert len(deploys.calls) == (2 if fresh else 1)


def test_a_live_run_includes_the_infrastructure_that_its_check_run_showed(deploys: Deploys):
    check = deploys.check(SAYS_YES)
    assert call("bay_op_status", operation_id=check)["infra_roles"] is True
    deploys.cache(False)  # it would choose otherwise now, so the choice is passed on
    assert deploys.live(check)["status"] == "succeeded"
    assert deploys.calls == [
        ["deploy", "--", "production", "--check"],
        ["deploy", "--rig", "--", "production"],
    ]


@pytest.mark.parametrize("choice", [True, None])
def test_a_live_run_does_not_add_infrastructure(choice: bool | None, deploys: Deploys):
    check = deploys.check(SAYS_NO)
    deploys.cache(choice)
    assert refusal(deploys.live(check)) == ("APPROVAL_REQUIRED", "PLAN_STALE")
    deploys.cache(False)
    assert deploys.live(check)["status"] == "succeeded"
    assert deploys.calls[1:] == [["deploy", "--", "production"]]


def test_a_check_run_that_does_not_name_its_choice_does_not_count(deploys: Deploys):
    check = deploys.check("something else")
    deploys.cache(False)
    assert refusal(deploys.live(check)) == ("APPROVAL_REQUIRED", "CHECK_REQUIRED")


@pytest.mark.parametrize("fixed", [{"rig": True}, {"tags": ["traefik"]}, {"playbook": "provision"}])
def test_without_a_choice_there_is_nothing_to_compare(fixed: dict[str, Any], deploys: Deploys):
    check = deploys.check("something else", **fixed)
    assert deploys.live(check, **fixed)["status"] == "succeeded"
    assert [args[:-1] for args in deploys.calls[:1]] == deploys.calls[1:]


@pytest.mark.parametrize("choice", [True, False])
def test_the_runner_reads_the_choice_of_the_real_bay(
    choice: bool, fleet: Path, monkeypatch: pytest.MonkeyPatch
):
    """The words are in ``commands/ops.py``. Without them no live deploy gets through."""
    monkeypatch.setattr(ops, "_fleet_gate", lambda *_a, **_k: None)
    monkeypatch.setattr(ops, "_validate_env", lambda *_a, **_k: None)
    monkeypatch.setattr(ops, "_check_rig_state", lambda *_a: choice)
    monkeypatch.setattr(ops, "_run_playbook", lambda *_a, **_k: print("PLAY [x]"))
    monkeypatch.setattr(ops, "_show_headscale_onboarding", lambda _cx: None)
    valid = SimpleNamespace(total_issues=0)
    monkeypatch.setattr("bay_cli.commands.validate.run_validation", lambda *_a, **_k: valid)
    argv = [f"--fleet={fleet}", "deploy", "--", "production", "--check"]
    done = CliRunner().invoke(app, argv)
    assert done.exit_code == 0, done.output
    reader, writer = os.pipe()
    sink = os.open(os.devnull, os.O_WRONLY)
    with os.fdopen(writer, "wb") as stream:
        stream.write(done.output.encode())
    with os.fdopen(reader, "rb", buffering=0) as stream:
        pump = runner_module._LogPump(stream, sink, SecretScrubber())
        pump.join(LONG)
    os.close(sink)
    assert pump.infra_roles is choice and pump.saw_play


# ── P1-62: read-only operations ─────────────────────────────────────────────

WAITS = """
import time
time.sleep(60)
"""


@pytest.fixture
def manager(tmp_path: Path) -> Iterator[OperationManager]:
    script = tmp_path / "waits.py"
    script.write_text(textwrap.dedent(WAITS))
    made = OperationManager(command=(sys.executable, "-P", str(script)), cancel_grace_seconds=LONG)
    set_operation_manager(made)
    yield made
    for operation in list(made._started.values()):
        child = (read_json(operation.files.meta) or {}).get("child_pid")
        with contextlib.suppress(ProcessLookupError, TypeError):
            os.killpg(child, 9)
        operation.process.kill()
        operation.process.wait()
    set_operation_manager(None)


def start(manager: OperationManager, fleet: Path, *, mutating: bool = False) -> OperationSnapshot:
    return manager.start(
        "bay_plan",
        ["plan"],
        fleet_dir=fleet,
        mutating=mutating,
        ctx=ToolContext(config=McpConfig(mode="deploy")),
        wait_seconds=0,
    )


def test_a_fleet_runs_four_reads_at_once(manager: OperationManager, fleet: Path, home: Path):
    assert MAX_RUNNING_READS == 4
    running = [start(manager, fleet).operation_id for _ in range(MAX_RUNNING_READS)]
    other_server = OperationManager(command=manager._command)  # it started none of them
    for busy in (manager, other_server):
        with pytest.raises(McpToolError, match="busy") as excinfo:
            start(busy, fleet)
        assert excinfo.value.code == "POLICY_REFUSED"
        assert excinfo.value.data["reason"] == "fleet_busy"
        assert set(excinfo.value.data["operation_ids"]) == set(running)

    start(manager, make_fleet(home / "other", "other"))  # the limit is per fleet
    start(manager, fleet, mutating=True)  # and a deploy does not wait for reads
    with pytest.raises(McpToolError, match="busy"):
        start(manager, fleet)  # nor does it count as one

    assert manager.cancel(running[0], fleet_dir=fleet).status != "running"
    assert start(manager, fleet).status == "running"


def test_dead_and_unknown_operations_do_not_count(manager: OperationManager, fleet: Path):
    running = [start(manager, fleet).operation_id for _ in range(MAX_RUNNING_READS)]
    killed = manager._started[running[0]]
    child = (read_json(killed.files.meta) or {})["child_pid"]
    killed.process.kill()
    killed.process.wait()
    os.killpg(child, 9)
    damaged = OpFiles(fleet_ops_dir(fleet), "op-20260101T000000000-00000000")
    write_json(damaged.cmd, {"kind": "bay_plan"})  # just written, so it looks like a start
    assert start(manager, fleet).status == "running"


def test_a_read_only_session_cancels_reads_and_nothing_else(
    manager: OperationManager, fleet: Path
):
    check = start(manager, fleet).operation_id
    deploy = start(manager, fleet, mutating=True).operation_id
    refused = call("bay_op_cancel", "read-only", operation_id=deploy)
    assert refusal(refused)[0] == "MUTATION_DISABLED"
    assert refused["error"]["required_mode"] == "deploy"
    assert manager.get_status(deploy, fleet_dir=fleet).status == "running"

    unknown = OpFiles(fleet_ops_dir(fleet), "op-20260101T000000000-00000000")
    write_json(unknown.cmd, {"kind": "bay_plan"})  # it does not say that it changes nothing
    refused = call("bay_op_cancel", "read-only", operation_id=unknown.operation_id)
    assert refusal(refused)[0] == "MUTATION_DISABLED"

    done = call("bay_op_cancel", "read-only", operation_id=check)
    assert (done["status"], done["cancel_requested"]) == ("cancelled", True)
    assert call("bay_op_cancel", operation_id=deploy)["status"] == "cancelled"
