"""``bay mcp`` as a real process: nothing but the server may touch the JSON-RPC pipes."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from bay_cli.context import package_root

TIMEOUT = 60


def run(
    args: list[str], tmp_path: Path, messages: list[dict[str, Any]] | None = None, **env: str
) -> subprocess.CompletedProcess[str]:
    """Run Python with ``args``, no fleet configured, and ``messages`` on stdin."""
    base = {k: v for k, v in os.environ.items() if not k.startswith("BAY")}
    return subprocess.run(
        [sys.executable, *args],
        input="".join(json.dumps(m) + "\n" for m in messages or []),
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
        cwd=tmp_path,
        env={**base, "XDG_CONFIG_HOME": str(tmp_path / "config"), **env},
    )


def request(req_id: int, method: str, **params: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}


def replies(result: subprocess.CompletedProcess[str]) -> dict[Any, dict[str, Any]]:
    """Every line of stdout, which must all be JSON-RPC, by id."""
    messages = [json.loads(line) for line in result.stdout.splitlines()]
    assert all(m["jsonrpc"] == "2.0" for m in messages)
    return {m.get("id"): m for m in messages}


def test_python_dash_m_runs_the_cli(tmp_path: Path):
    """The guard matters: without it every child command would do nothing and exit 0."""
    good = run(["-m", "bay_cli", "mcp", "--help"], tmp_path)
    assert good.returncode == 0
    assert "--mode" in good.stdout
    bad = run(["-m", "bay_cli", "nonexistent"], tmp_path)
    assert bad.returncode != 0
    assert "nonexistent" in bad.stderr


def test_a_real_session(tmp_path: Path):
    result = run(
        ["-m", "bay_cli", "mcp", "--mode", "knowledge"],
        tmp_path,
        [
            request(1, "initialize", protocolVersion="2025-06-18"),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            request(2, "tools/list"),
            request(3, "resources/read", uri="bay://skill"),
            request(4, "ping"),
        ],
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    by_id = replies(result)
    assert set(by_id) == {1, 2, 3, 4}
    assert by_id[1]["result"]["protocolVersion"] == "2025-06-18"
    assert "Mode: knowledge." in by_id[1]["result"]["instructions"]
    skill = (package_root() / "SKILL.md").read_text(encoding="utf-8")
    assert by_id[3]["result"]["contents"][0]["text"] == skill


def test_the_fleet_option_pins_the_server(tmp_path: Path):
    fleet = tmp_path / "demo"
    fleet.mkdir()
    (fleet / "bay.fleet.toml").write_text('name = "demo"\n')
    hello = [request(1, "initialize")]
    for args, env in (
        (["mcp", "--fleet", str(fleet)], {}),
        (["--fleet", str(fleet), "mcp"], {}),
        (["mcp"], {"BAY_FLEET": str(fleet)}),
    ):
        result = run(["-m", "bay_cli", *args], tmp_path, hello, **env)
        instructions = replies(result)[1]["result"]["instructions"]
        assert "locked to the fleet `demo`" in instructions
        assert "Mode: read-only." in instructions

    # Standing in a fleet does not select it, and a wrong fleet stops the server.
    result = run(["-m", "bay_cli", "mcp"], tmp_path, hello)
    assert "locked" not in replies(result)[1]["result"]["instructions"]
    for args, reason in (
        (["--fleet", "nope"], "not a fleet: nope"),
        (["--log-file", "/dev/null/x.log"], "cannot open the log file"),
    ):
        result = run(["-m", "bay_cli", "mcp", *args], tmp_path, hello)
        assert result.returncode != 0
        assert result.stdout == ""  # stdout is the protocol pipe, also for an error
        assert reason in result.stderr


NOISY_SERVER = """
import os, subprocess, sys
from pathlib import Path
from bay_cli.mcp.config import McpConfig
from bay_cli.mcp.registry import McpRegistry, ToolSpec
from bay_cli.mcp.server import BayMcpServer
from bay_cli.mcp.transport import StdioIsolation

def noisy(args, context):
    print("noise: print")
    sys.__stdout__.write("noise: old stdout\\n")  # stays in a buffer until the end
    os.write(1, b"noise: fd 1\\n")
    child = "import os, sys; os.write(1, b'noise: child\\\\n' + sys.stdin.buffer.read())"
    subprocess.run([sys.executable, "-c", child], check=True)  # inherits FD 0 and FD 1
    fds = "import os; print(sorted(int(f) for f in os.listdir('/proc/self/fd') if int(f) > 2))"
    # close_fds=False: only the inheritable flag keeps the private pipes out of the child.
    leaked = subprocess.run([sys.executable, "-c", fds], close_fds=False, stdout=subprocess.PIPE)
    return {"ok": True, "input": sys.stdin.read(), "fds": leaked.stdout.decode().strip()}

registry = McpRegistry()
registry.add_tool(ToolSpec("noisy", "noisy", {"type": "object"}, noisy, "knowledge"))

def identity():
    return [(os.fstat(fd).st_dev, os.fstat(fd).st_ino, os.get_inheritable(fd)) for fd in (0, 1)]

log = Path(sys.argv[1]) if len(sys.argv) > 1 else None
before, stdout = identity(), sys.stdout
with StdioIsolation(log_file=log) as stdio:
    assert identity() != before
    assert sys.stdout is not stdout
    assert not os.get_inheritable(stdio.proto_in.fileno())
    assert not os.get_inheritable(stdio.proto_out.fileno())
    BayMcpServer(McpConfig(), registry=registry).serve(stdio.proto_in, stdio.proto_out)
assert identity() == before
assert sys.stdout is stdout
print("RESTORED")
"""


@pytest.mark.parametrize("with_log_file", [True, False])
def test_noise_and_children_cannot_touch_the_protocol(tmp_path: Path, with_log_file: bool):
    script = tmp_path / "noisy_server.py"
    script.write_text(NOISY_SERVER)
    log = tmp_path / "logs" / "mcp.log"
    if with_log_file:
        log.parent.mkdir()
        log.write_text("earlier\n")
        log.chmod(0o644)
    messages = [request(i, "tools/call", name="noisy", arguments={}) for i in range(1, 6)]
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    args = [str(script), *([str(log)] if with_log_file else [])]
    result = run(args, tmp_path, messages, TMPDIR=str(scratch))

    assert result.returncode == 0, result.stderr
    *frames, last = result.stdout.splitlines()
    assert last == "RESTORED"
    by_id = {m["id"]: m["result"]["structuredContent"] for m in map(json.loads, frames)}
    # Every request was answered, so no child ate one, and each child saw an empty stdin.
    assert set(by_id) == {1, 2, 3, 4, 5}
    assert all(content["input"] == "" for content in by_id.values())
    assert len({content["fds"] for content in by_id.values()}) == 1

    assert list(scratch.iterdir()) == []  # the temporary log has no name on the disk
    if with_log_file:
        assert stat.S_IMODE(log.stat().st_mode) == 0o600
        text = log.read_text()
        assert text.startswith("earlier\n")
        for source in ("print", "old stdout", "fd 1", "child"):
            assert text.count(f"noise: {source}\n") == 5, source


def test_a_failed_start_puts_everything_back(tmp_path: Path):
    script = tmp_path / "fail.py"
    script.write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "from bay_cli.errors import BayError\n"
        "from bay_cli.mcp.transport import StdioIsolation\n"
        "try:\n"
        "    StdioIsolation(log_file=Path('/dev/null/x.log')).__enter__()\n"
        "except BayError as exc:\n"
        "    print('refused:', exc, sys.stdin.read())\n"
    )
    result = run([str(script)], tmp_path, [{"still": "readable"}])
    assert result.returncode == 0, result.stderr
    assert "refused: cannot open the log file" in result.stdout
    assert "readable" in result.stdout
