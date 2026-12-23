"""Regression tests for the bayd findings of the 2026-12 audit (P1-13 to P1-28)."""
from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import os
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from bay_cli.v3_client import BaydClient, BaydClientError
from bay_reconcile.models import ContainerSpec, ContainerState, ReconcilerConfig
from bay_spec import (
    BuildTargetSpec,
    HostManifest,
    compile_box_manifest,
    generate_box_keypair,
    generate_signing_keypair,
    sign_manifest,
)
from bay_spec.secrets import SecretDecryptionError
from bayd import BaydConfig, HostBuilder, HostReconciler, StateStore, TelemetryRegistry
from bayd.builder import WebhookAuthError, image_repository, normalize_repo
from bayd.config import config_from_dict
from bayd.forensics import scrub_logs
from bayd.reconciler import ManifestRefusedError
from bayd.server import BaydHTTPServer, create_server
from bayd.state import BaydState, HostShuttingDown

HELPER = Path(__file__).resolve().parent / "test_bayd_reconciler_and_forensics.py"
SRC = Path(__file__).resolve().parents[1] / "src"
BEARER = "test-bearer-token"
HOOK_SECRET = "hook-secret-value"
#: In two parts, so that the leak scan of this repo does not take the header for a key.
PEM_KIND = "PRIVATE" + " KEY"


def _load_fake_docker_client_cls() -> Any:
    spec = importlib.util.spec_from_file_location("_bayd_fake_docker_helper_p1", HELPER)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.FakeDockerClient


class FakeDocker(_load_fake_docker_client_cls()):  # type: ignore[misc]
    """The shared fake, plus what a container does after its start."""

    def __init__(self) -> None:
        super().__init__()
        self.observed = 0
        self.observe_error: Exception | None = None
        #: Container name -> the state fields it has right after a good start.
        self.after_start: dict[str, dict[str, Any]] = {}
        self.exit_codes: dict[str, int] = {}
        self.on_create: Callable[[str], None] | None = None

    def observe(self, managed_label: str) -> dict[str, ContainerState]:
        self.observed += 1
        if self.observe_error is not None:
            raise self.observe_error
        observed: dict[str, ContainerState] = super().observe(managed_label)
        return observed

    def create(self, spec: ContainerSpec, *, name_override: str | None = None) -> None:
        name = name_override or spec.name
        if self.on_create is not None:
            self.on_create(name)
        super().create(spec, name_override=name_override)
        self.containers[name] = replace(
            self.containers[name], **self.after_start.get(spec.name, {})
        )
        if spec.name in self.exit_codes:
            self.raw_attrs[name] = {"State": {"ExitCode": self.exit_codes[spec.name]}}


class Box:
    """One bayd without its HTTP server."""

    def __init__(self, tmp_path: Path, *, build_runner: Any = None, **overrides: Any) -> None:
        self.config = _config(tmp_path, **overrides)
        self.docker = FakeDocker()
        self.state = StateStore(self.config.state_dir)
        self.telemetry = TelemetryRegistry()
        self.reconciler = HostReconciler(self.config, self.docker, self.state, self.telemetry)
        self.builder = HostBuilder(
            self.config, self.reconciler, self.state, self.telemetry, build_runner=build_runner
        )

    def receipt(self) -> dict[str, Any]:
        path = self.config.receipts_dir / "prod.json"
        loaded: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        return loaded

    def push(self, payload: Mapping[str, Any], *, secret: str = HOOK_SECRET, **headers: str) -> Any:
        body = json.dumps(payload).encode("utf-8")
        hdrs = {k.replace("_", "-"): v for k, v in headers.items()}
        return self.builder.handle_github_webhook(
            {"X-Hub-Signature-256": _github_sig(body, secret), **hdrs}, body
        )


def _config(tmp_path: Path, **overrides: Any) -> BaydConfig:
    base = BaydConfig(
        listen_host="127.0.0.1",
        listen_port=0,
        box_name="box-a",
        env="prod",
        state_dir=tmp_path / "state",
        receipts_dir=tmp_path / "receipts",
        forensics_dir=tmp_path / "forensics",
        env_dir=tmp_path / "env",
        config_dir=tmp_path / "config",
        bearer_token=BEARER,
        github_webhook_secrets={"default": HOOK_SECRET},
        reconciler_config=ReconcilerConfig(
            healthcheck_timeout=0.05, healthcheck_poll=0.01, canary_settle_seconds=0.01
        ),
        apply_settle_seconds=0.02,
    )
    return replace(base, **overrides)


def _manifest(
    manifest_id: str,
    *projects: dict[str, Any],
    box: str = "box-a",
    **kwargs: Any,
) -> HostManifest:
    return compile_box_manifest(
        fleet_name="demo",
        box_name=box,
        env=kwargs.pop("env", "prod"),
        manifest_id=manifest_id,
        projects=list(projects),
        env_dir=".",  # bayd puts a relative path below its own ``env_dir``
        **kwargs,
    )


def _web(tag: str = "1.0", **extra: Any) -> dict[str, Any]:
    return {"name": "web", "image": f"ghcr.io/example/web:{tag}", **extra}


def _github_sig(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


@contextmanager
def _serving(
    config: BaydConfig, docker: FakeDocker, **kwargs: Any
) -> Iterator[tuple[str, BaydHTTPServer]]:
    server = create_server(config, docker_client=docker, **kwargs)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _request(
    url: str, payload: Any = None, *, accept: str = "application/json"
) -> tuple[int, str]:
    """POST ``payload`` (GET without one) and return the status and the body text."""
    req = urllib.request.Request(
        url,
        data=None if payload is None else json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {BEARER}", "Accept": accept},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, exc.read().decode("utf-8")


def _wait_for(condition: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.01)


# ── P1-13: a manifest for another box ───────────────────────────────────────


@pytest.mark.parametrize(
    ("route", "accept"),
    [
        ("/v1/plan", "application/json"),
        ("/v1/apply", "application/json"),
        ("/v1/apply", "application/x-ndjson"),
        ("/v1/adopt", "application/json"),
    ],
)
def test_a_signed_manifest_for_another_box_is_refused(
    tmp_path: Path, route: str, accept: str
) -> None:
    pub, priv = generate_signing_keypair()
    config = _config(tmp_path, signing_public_key_b64=pub, require_signed_manifests=True)
    docker = FakeDocker()
    manifest = _manifest("mf-b", _web(), box="box-b", signing_private_key_b64=priv)
    with _serving(config, docker) as (url, server):
        code, text = _request(f"{url}{route}", {"manifest": manifest.to_dict()}, accept=accept)
        assert server.reconciler.state.load().current_manifest is None
    body = json.loads(text)
    assert code == 409
    assert body["ok"] is False
    assert (body["manifest_box"], body["box"]) == ("box-b", "box-a")
    assert "box-a" in body["error"] and "box-b" in body["error"]
    assert (docker.calls, docker.observed) == ([], 0)


def test_the_box_check_needs_both_names(tmp_path: Path) -> None:
    unnamed = Box(tmp_path / "1", box_name="")
    assert unnamed.reconciler.apply(_manifest("m", _web(), box="box-b"))["ok"] is True
    named = Box(tmp_path / "2")
    no_box = replace(_manifest("m", _web()), box_name="")
    assert named.reconciler.apply(no_box)["ok"] is True


@pytest.mark.parametrize("accept", ["application/json", "application/x-ndjson"])
def test_an_empty_manifest_cannot_remove_every_container(tmp_path: Path, accept: str) -> None:
    docker = FakeDocker()
    empty = _manifest("mf-empty").to_dict()
    with _serving(_config(tmp_path), docker) as (url, server):
        server.reconciler.apply(_manifest("mf-1", _web()))
        docker.calls.clear()
        request = {"manifest": empty, "remove_orphans": True}
        code, text = _request(f"{url}/v1/apply", request, accept=accept)
        assert code == 409
        assert "every managed container" in json.loads(text)["error"]
        assert docker.calls == []
        assert "web" in docker.containers
        # The plan stays possible: the CLI uses it to list what a manifest leaves out.
        code, text = _request(f"{url}/v1/plan", request)
        assert code == 200
        assert json.loads(text)["summary"] == {"Remove": 1}


def test_another_env_is_only_a_warning(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    box = Box(tmp_path)
    assert box.reconciler.apply(_manifest("m", _web(), env="production"))["ok"] is True
    warning = capsys.readouterr().err
    assert "'production'" in warning and "'prod'" in warning


# ── P1-14: rollback target ──────────────────────────────────────────────────


def _bad(box: Box, manifest_id: str) -> None:
    box.docker.fail_on_create.add("web")
    assert box.reconciler.apply(_manifest(manifest_id, _web("bad")))["ok"] is False
    box.docker.fail_on_create.clear()


def test_rollback_after_two_failed_applies_gives_the_good_manifest(tmp_path: Path) -> None:
    box = Box(tmp_path)
    assert box.reconciler.apply(_manifest("good", _web("1.0")))["ok"] is True
    _bad(box, "bad-1")
    _bad(box, "bad-2")
    result = box.reconciler.rollback()
    assert result["ok"] is True
    assert result["rolled_back_to"] == "good"
    assert box.docker.containers["web"].image == "ghcr.io/example/web:1.0"
    # A second rollback, for example a retry after a timeout, stays on the good one.
    assert box.reconciler.rollback()["rolled_back_to"] == "good"


def test_a_repeated_apply_keeps_the_older_rollback_target(tmp_path: Path) -> None:
    box_pub, box_priv = generate_box_keypair()
    box = Box(tmp_path, box_private_key_b64=box_priv)
    box.reconciler.apply(_manifest("v1", _web("1.0")))
    for manifest_id in ("v2", "v2-again"):
        # Sealed twice: the payload bytes differ, the content does not.
        sealed = _manifest(
            manifest_id,
            _web("2.0"),
            secrets={"web": {"API_SECRET": "sealed-value"}},
            box_public_key_b64=box_pub,
            compiled_at=manifest_id,
        )
        assert box.reconciler.apply(sealed)["ok"] is True
    assert box.reconciler.rollback()["rolled_back_to"] == "v1"


def test_two_good_applies_still_roll_back_and_forward(tmp_path: Path) -> None:
    box = Box(tmp_path)
    box.reconciler.apply(_manifest("v1", _web("1.0")))
    box.reconciler.apply(_manifest("v2", _web("2.0")))
    assert box.reconciler.rollback()["rolled_back_to"] == "v1"
    assert box.reconciler.rollback()["rolled_back_to"] == "v2"


def test_a_state_file_without_the_new_key_counts_as_good() -> None:
    assert BaydState.from_dict({"current_manifest": {}}).current_ok is True
    assert BaydState.from_dict({"current_ok": False}).current_ok is False
    assert BaydState.from_dict(BaydState(current_ok=False).to_dict()).current_ok is False


def test_rollback_reads_its_target_under_the_host_lock(tmp_path: Path) -> None:
    box = Box(tmp_path)
    box.reconciler.apply(_manifest("v1", _web("1.0")))
    box.reconciler.apply(_manifest("v2", _web("2.0")))
    results: list[dict[str, Any]] = []
    thread = threading.Thread(target=lambda: results.append(box.reconciler.rollback()))
    with box.state.host_lock():
        thread.start()
        time.sleep(0.1)
        with box.state.update() as st:
            st.previous_manifest = _manifest("v3", _web("3.0")).to_dict()
    thread.join(timeout=10)
    assert results[0]["rolled_back_to"] == "v3"


def test_rollback_to_a_manifest_of_another_box_answers_409(tmp_path: Path) -> None:
    docker = FakeDocker()
    with _serving(_config(tmp_path), docker) as (url, server):
        with server.reconciler.state.update() as st:
            st.previous_manifest = _manifest("mf-b", _web(), box="box-b").to_dict()
        code, text = _request(f"{url}/v1/rollback", {})
    assert code == 409
    assert json.loads(text)["manifest_box"] == "box-b"
    assert docker.calls == []


# ── P1-15: the client goes away during a streamed apply ─────────────────────


def test_a_dead_stream_callback_does_not_stop_the_apply(tmp_path: Path) -> None:
    box = Box(tmp_path)

    def stream_cb(event: dict[str, Any]) -> None:
        if event["event"] == "execute":
            raise BrokenPipeError("client is gone")

    result = box.reconciler.apply(_manifest("mf-1", _web()), stream_cb=stream_cb)
    assert result["ok"] is True
    assert box.receipt()["result"] == "ok"
    state = box.state.load()
    assert state.current_manifest is not None
    assert state.current_manifest["manifest_id"] == "mf-1"
    assert [entry["manifest_id"] for entry in state.applied_history] == ["mf-1"]


def test_an_apply_ends_after_the_client_closed_its_socket(tmp_path: Path) -> None:
    docker = FakeDocker()
    client_closed = threading.Event()
    docker.on_create = lambda name: assert_true(client_closed.wait(10))
    config = _config(tmp_path)
    body = json.dumps({"manifest": _manifest("mf-1", _web()).to_dict()}).encode("utf-8")
    with _serving(config, docker) as (_url, server):
        with socket.create_connection(server.server_address[:2], timeout=10) as sock:
            sock.sendall(
                (
                    "POST /v1/apply HTTP/1.1\r\nHost: localhost\r\n"
                    f"Authorization: Bearer {BEARER}\r\nAccept: application/x-ndjson\r\n"
                    f"Content-Length: {len(body)}\r\n\r\n"
                ).encode()
                + body
            )
            assert sock.recv(16).startswith(b"HTTP/1.1 200")
            # An RST instead of a FIN: the next write of the server fails at once.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\1\0\0\0\0\0\0\0")
        client_closed.set()
        _wait_for(
            lambda: bool(server.reconciler.state.load().applied_history), "the end of the apply"
        )
    assert json.loads((config.receipts_dir / "prod.json").read_text())["result"] == "ok"


def assert_true(value: bool) -> None:
    assert value


def test_a_reconciler_error_still_reaches_the_stream(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.observe_error = OSError("docker socket is gone")
    with _serving(_config(tmp_path), docker) as (url, _server):
        code, text = _request(
            f"{url}/v1/apply",
            {"manifest": _manifest("mf-1", _web()).to_dict()},
            accept="application/x-ndjson",
        )
    last = json.loads(text.splitlines()[-1])
    assert code == 200
    assert last["event"] == "error"
    assert last["error"] == "OSError: docker socket is gone"


# ── P1-16: scrubber ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("line", "clean"),
    [
        ('DB_PASSWORD="hunter2 x"', 'DB_PASSWORD="[REDACTED]"'),
        ("password='hunter2'", "password='[REDACTED]'"),
        ('webhook_secret = "hunter2"', 'webhook_secret = "[REDACTED]"'),
        ('{"password": "hunter2", "port": 1}', '{"password": "[REDACTED]", "port": 1}'),
        ('{"DB_PASS":"hunter2"}', '{"DB_PASS":"[REDACTED]"}'),
        (r'{"m":"{\"token\":\"hunter2\"}"}', r'{"m":"{\"token\":\"[REDACTED]\"}"}'),
        ("postgres://app:hunter2@db:5432/x", "postgres://app:[REDACTED]@db:5432/x"),
        ("redis://:hunter2@cache:6379", "redis://:[REDACTED]@cache:6379"),
        ("Authorization: Basic aHVudGVyMg==", "Authorization: [REDACTED]"),
        ("curl -H 'Authorization: Basic aHVu' /x", "curl -H 'Authorization: [REDACTED]' /x"),
        ("Authorization: Bearer hunter2", "Authorization: [REDACTED]"),
        ("Set-Cookie: sid=hunter2; Path=/", "Set-Cookie: [REDACTED]"),
        ("x-api-key: hunter2", "x-api-key: [REDACTED]"),
        ("ENCRYPTION_KEY=hunter2 JWT_KEY=hunter2", "ENCRYPTION_KEY=[REDACTED] JWT_KEY=[REDACTED]"),
        ("GET /?apikey=hunter2&page=3 HTTP/1.1", "GET /?apikey=[REDACTED]&page=3 HTTP/1.1"),
        ("API_TOKEN=hunter2, retry=3", "API_TOKEN=[REDACTED], retry=3"),
        ('api_keys=["hunter2", "x"] done', "api_keys=[REDACTED] done"),
        ('api_keys=["hunter2",', "api_keys=[[REDACTED]"),
        (f"-----BEGIN {PEM_KIND}-----\nhunter2", "[REDACTED_PEM_BLOCK]"),
        (f"hunter2\n-----END {PEM_KIND}-----\nup", "[REDACTED_PEM_BLOCK]\nup"),
        ("mail to alice@example.com", "mail to [REDACTED_EMAIL]"),
    ],
)
def test_scrub_removes_the_common_secret_forms(line: str, clean: str) -> None:
    assert scrub_logs(line) == clean


@pytest.mark.parametrize(
    "text",
    [
        "api_keys=[\none\ntwo",
        "password: |\n  one\n  two",
        '"credentials": {\n  "a": 1',
        "author=alice",
        "password=null",
        "https://app.example.com:8080/login",
        "listening on :8080",
    ],
)
def test_scrub_keeps_lone_openers_and_harmless_text(text: str) -> None:
    assert scrub_logs(text) == text


def test_scrub_replaces_known_values_in_every_spelling() -> None:
    secret = 'p@ss"w0rd'
    text = f"a {secret} b {json.dumps(secret)} c p%40ss%22w0rd d prod"
    assert scrub_logs(text, extra_secrets=[secret, "prod", ""]) == (
        'a [REDACTED] b "[REDACTED]" c [REDACTED] d prod'
    )


def test_scrub_is_not_slow_on_hostile_text() -> None:
    started = time.monotonic()
    for text in ("a." * 50_000, '"password": {' * 5_000, "\\" * 50_000):
        scrub_logs(text)
    scrub_logs("-----BEGIN X-----" * 2_000)
    assert time.monotonic() - started < 5


def test_logs_are_scrubbed_with_the_secrets_of_the_box_by_default(tmp_path: Path) -> None:
    box_pub, box_priv = generate_box_keypair()
    docker = FakeDocker()
    config = _config(tmp_path, box_private_key_b64=box_priv)
    manifest = _manifest(
        "mf-1",
        _web(),
        secrets={"web": {"DATABASE_DSN": "sealed-dsn-value", "SHORT": "abc"}},
        box_public_key_b64=box_pub,
    )
    with _serving(config, docker) as (url, server):
        server.reconciler.apply(manifest)
        # A value that only the env file of an older service holds, and one that only the
        # running container has (a v2 deploy made it).
        (config.env_dir / "old.env").write_text("OLD=file-only$$value\n", encoding="utf-8")
        docker.containers["web"] = replace(
            docker.containers["web"], env={"SMTP_TOKEN": "container-only", "PATH": "/usr/bin"}
        )
        raw = "dsn sealed-dsn-value\nfile-only$value\ncontainer-only\nabc in /usr/bin"
        docker.container_logs["web"] = raw
        code, text = _request(f"{url}/v1/logs/web")
        body = json.loads(text)
        assert (code, body["scrubbed"]) == (200, True)
        assert body["logs"] == "dsn [REDACTED]\n[REDACTED]\n[REDACTED]\nabc in /usr/bin"
        # An old CLI always sends the flag, and the raw text stays possible.
        assert json.loads(_request(f"{url}/v1/logs/web?scrub=1")[1])["logs"] == body["logs"]
        explicit = json.loads(_request(f"{url}/v1/logs/web?scrub=0")[1])
        assert (explicit["scrubbed"], explicit["logs"]) == (False, raw)


def test_failure_details_and_reasons_are_scrubbed(tmp_path: Path) -> None:
    box = Box(tmp_path)

    def fail(name: str) -> None:
        raise RuntimeError(f"bad env for {name}: sealed-value-1 PASSWORD=other-secret")

    box.docker.on_create = fail
    result = box.reconciler.apply(
        _manifest("mf-1", _web(), secrets={"web": {"X": "sealed-value-1"}})
    )
    saved = "".join(p.read_text() for p in box.config.forensics_dir.glob("*.json"))
    assert result["ok"] is False
    assert "RuntimeError: bad env for web: [REDACTED]" in result["results"][0]["detail"]
    assert "RuntimeError: bad env for web: [REDACTED]" in result["forensics"][0]["reason"]
    for secret in ("sealed-value-1", "other-secret"):
        assert secret not in json.dumps(result)
        assert secret not in saved


# ── P1-17: forensics of a failed canary ─────────────────────────────────────


def test_a_failed_canary_gives_the_log_of_the_canary(tmp_path: Path) -> None:
    box = Box(tmp_path)
    web = {"zero_downtime": True}
    box.reconciler.apply(_manifest("v1", _web("1.0", **web)))
    box.docker.container_logs["web"] = "old container is fine"
    box.docker.container_logs["web-new"] = "canary cannot start\nDB_PASSWORD=canary-secret"
    box.docker.unhealthy_canaries.add("web-new")
    result = box.reconciler.apply(_manifest("v2", _web("2.0", **web)))
    bundle = result["forensics"][0]
    assert result["ok"] is False
    assert "canary cannot start" in bundle["log_tail"]
    assert "old container is fine" not in bundle["log_tail"]
    assert "canary-secret" not in json.dumps(result)
    assert bundle["image"] == "ghcr.io/example/web:2.0"
    assert bundle["health"] == "unhealthy"
    assert "canary cannot start" not in json.dumps(box.receipt())
    assert box.docker.containers["web"].image == "ghcr.io/example/web:1.0"


# ── P1-18: a container that crashes after its start ─────────────────────────


@pytest.mark.parametrize(
    "after_start",
    [
        {"status": "restarting", "health": None},
        {"status": "running", "health": None, "restart_count": 2},
        {"status": "exited", "health": None},
        {"status": "dead", "health": None},
    ],
)
def test_a_container_that_does_not_stay_up_fails_the_apply(
    tmp_path: Path, after_start: dict[str, Any]
) -> None:
    box = Box(tmp_path)
    box.reconciler.apply(_manifest("v1", _web("1.0")))
    box.docker.after_start["web"] = after_start
    result = box.reconciler.apply(_manifest("v2", _web("2.0")))
    assert result["ok"] is False
    assert result["changed"] is True
    assert [b["container_name"] for b in result["forensics"]] == ["web"]
    assert result["results"][0]["status"] == "failed"
    receipt = box.receipt()
    assert receipt["result"] == "failed"
    assert receipt["containers"][0]["failed"] is True
    state = box.state.load()
    assert state.applied_history[-1]["failed_containers"] == ["web"]
    assert state.current_ok is False
    # The crashed version never becomes a rollback target.
    box.docker.after_start.clear()
    assert box.reconciler.rollback()["rolled_back_to"] == "v1"


def test_a_crash_inside_the_settle_time_is_seen(tmp_path: Path) -> None:
    box = Box(tmp_path, apply_settle_seconds=10.0)
    box.docker.after_start["web"] = {"health": None}

    def crash(event: dict[str, Any]) -> None:
        if event["event"] == "settle":
            threading.Timer(
                0.1,
                lambda: box.docker.containers.update(
                    web=replace(box.docker.containers["web"], status="restarting")
                ),
            ).start()

    started = time.monotonic()
    result = box.reconciler.apply(_manifest("v1", _web()), stream_cb=crash)
    assert result["ok"] is False
    assert time.monotonic() - started < 5  # the wait ends when nothing is left to watch


@pytest.mark.parametrize(
    ("policy", "exit_code", "ok"),
    [("no", 0, True), ("on-failure", 0, True), ("no", 3, False), ("unless-stopped", 0, False)],
)
def test_the_end_of_a_one_shot_container_is_no_crash(
    tmp_path: Path, policy: str, exit_code: int, ok: bool
) -> None:
    box = Box(tmp_path)
    box.docker.after_start["web"] = {"status": "exited", "health": None}
    box.docker.exit_codes["web"] = exit_code
    result = box.reconciler.apply(_manifest("v1", _web(restart_policy=policy)))
    assert result["ok"] is ok


def test_an_unchanged_container_is_not_judged(tmp_path: Path) -> None:
    box = Box(tmp_path, apply_settle_seconds=30.0)
    manifest = _manifest("v1", _web())
    started = time.monotonic()
    box.reconciler.apply(manifest)  # healthy at once, so there is no wait
    box.docker.containers["web"] = replace(box.docker.containers["web"], status="exited")
    result = box.reconciler.apply(manifest)
    assert result["plan"] == {"NoOp": 1}
    assert result["ok"] is True
    assert time.monotonic() - started < 5


# ── P1-19: replica names ────────────────────────────────────────────────────


def test_a_service_with_a_number_does_not_get_the_secrets_of_another(tmp_path: Path) -> None:
    box_pub, box_priv = generate_box_keypair()
    box = Box(tmp_path, box_private_key_b64=box_priv)
    manifest = _manifest(
        "mf-1",
        {"name": "api", "image": "ghcr.io/example/api:1"},
        {"name": "api-2", "image": "ghcr.io/example/other:1"},
        _web(replicas=2),
        secrets={"api": {"KEY": "api-secret"}, "web": {"KEY": "web-secret"}},
        box_public_key_b64=box_pub,
    )
    box.reconciler.apply(manifest)
    env = {name: dict(spec.env) for name, spec in box.docker.created_specs.items()}
    assert env == {
        "api": {"KEY": "api-secret"},
        "api-2": {},
        "web-1": {"KEY": "web-secret"},
        "web-2": {"KEY": "web-secret"},
    }


# ── P1-20: work that bayd does not do ───────────────────────────────────────


def test_missing_hooks_are_reported_and_do_not_fail_the_apply(tmp_path: Path) -> None:
    box = Box(tmp_path)
    jobs = [{"name": "clean", "schedule": "daily", "command": "true"}]
    result = box.reconciler.apply(_manifest("mf-1", _web(jobs=jobs)))
    assert result["ok"] is True
    assert result["hooks"] == {"jobs": {"supported": False, "skipped": 1}}
    assert len(result["warnings"]) == 1
    assert "jobs" in result["warnings"][0]
    assert box.receipt()["result"] == "ok"
    quiet = box.reconciler.apply(_manifest("mf-2", _web("2.0")))
    assert (quiet["hooks"], quiet["warnings"]) == ({}, [])


def test_a_push_without_a_build_runner_is_unsupported_and_changes_nothing(tmp_path: Path) -> None:
    box = Box(tmp_path, circuit_breaker_threshold=1)
    box.reconciler.apply(_build_manifest())
    box.docker.calls.clear()
    for number in range(3):
        result = box.push(_push(), X_GitHub_Delivery=f"d-{number}")
        assert (result["ok"], result["status"]) == (False, "unsupported")
    assert box.docker.calls == []
    state = box.state.load()
    assert state.circuit_breakers == {}
    assert state.active_build_epochs == {}


# ── P1-21: a stop during an apply ───────────────────────────────────────────


def test_a_stop_refuses_new_changes_and_waits_for_the_running_one(tmp_path: Path) -> None:
    docker = FakeDocker()
    started, go_on = threading.Event(), threading.Event()

    def slow(name: str) -> None:
        started.set()
        assert_true(go_on.wait(10))

    docker.on_create = slow
    config = _config(tmp_path)
    request = {"manifest": _manifest("mf-1", _web()).to_dict()}
    later = {"manifest": _manifest("mf-2", _web("2.0")).to_dict()}
    answers: dict[str, tuple[int, str]] = {}

    def post(name: str, payload: Any) -> threading.Thread:
        def run() -> None:
            answers[name] = _request(f"{url}/v1/apply", payload)

        thread = threading.Thread(target=run)
        thread.start()
        return thread

    with _serving(config, docker) as (url, server):
        running = post("running", request)
        assert started.wait(10)
        queued = post("queued", later)
        _wait_for(lambda: server._running_changes == 2, "the second request")
        assert server.drain(0.05) is False
        for route in ("apply", "rollback", "webhook/pull-image", "webhook/github"):
            code, text = _request(f"{url}/v1/{route}", later)
            assert code == 503
            assert "stopping" in json.loads(text)["error"]
        assert _request(f"{url}/v1/status")[0] == 200
        go_on.set()
        assert server.drain(10) is True
        running.join(10)
        queued.join(10)
    assert answers["running"][0] == 200
    assert json.loads(answers["running"][1])["ok"] is True
    assert answers["queued"][0] == 503
    receipt = json.loads((config.receipts_dir / "prod.json").read_text())
    assert receipt["containers"][0]["image_ref"] == "ghcr.io/example/web:1.0"


def test_wait_until_idle_sees_a_lock_of_another_process(tmp_path: Path) -> None:
    holder, waiter = StateStore(tmp_path), StateStore(tmp_path)
    with holder.host_lock():
        assert waiter.wait_until_idle(0.1) is False
    assert waiter.wait_until_idle(0.1) is True
    waiter.begin_shutdown()
    with pytest.raises(HostShuttingDown), waiter.host_lock():
        pytest.fail("a stopping bayd must not start a change")


def test_sigterm_during_an_apply_still_writes_the_receipt(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config_file = tmp_path / "bayd.json"
    config_file.write_text(
        json.dumps(
            {
                "listen_port": 0,
                "box_name": "box-a",
                "bearer_token": BEARER,
                **{
                    key: str(getattr(config, key))
                    for key in ("state_dir", "receipts_dir", "forensics_dir", "env_dir")
                },
            }
        )
    )
    marker = tmp_path / "creating"
    script = tmp_path / "run_bayd.py"
    script.write_text(
        textwrap.dedent(
            f"""
            import importlib.util, pathlib, time
            spec = importlib.util.spec_from_file_location("helper", {str(HELPER)!r})
            helper = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(helper)

            class Slow(helper.FakeDockerClient):
                def create(self, *args, **kwargs):
                    pathlib.Path({str(marker)!r}).touch()
                    time.sleep(1.5)
                    super().create(*args, **kwargs)

            import bay_reconcile.sdk_client as sdk
            sdk.SdkDockerClient = lambda **kwargs: Slow()
            from bayd.__main__ import main
            raise SystemExit(main(["--config", {str(config_file)!r}]))
            """
        )
    )
    proc = subprocess.Popen(
        [sys.executable, str(script)],
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": str(SRC)},
    )
    try:
        assert proc.stderr is not None
        banner = proc.stderr.readline()
        url = "http://" + banner.rsplit(" ", 1)[-1].strip()
        answers: list[tuple[int, str]] = []
        thread = threading.Thread(
            target=lambda: answers.append(
                _request(f"{url}/v1/apply", {"manifest": _manifest("mf-1", _web()).to_dict()})
            )
        )
        thread.start()
        _wait_for(marker.exists, "the first container")
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=20) == 0
        thread.join(10)
    finally:
        proc.kill()
        proc.communicate()
    assert json.loads((config.receipts_dir / "prod.json").read_text())["result"] == "ok"
    assert answers[0][0] == 200


# ── P1-48, bayd half: every error gets a JSON answer ────────────────────────


def test_an_unexpected_error_is_a_scrubbed_json_500(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    docker = FakeDocker()
    with _serving(_config(tmp_path), docker) as (url, server):
        first = _manifest("v1", _web("1.0"), secrets={"web": {"X": "known-value-1"}})
        server.reconciler.apply(first)
        server.reconciler.apply(_manifest("v2", _web("2.0")))
        docker.observe_error = RuntimeError("daemon said known-value-1 TOKEN=abcdefgh")
        request = {"manifest": first.to_dict()}
        for route in ("plan", "apply", "rollback", "adopt"):
            code, text = _request(f"{url}/v1/{route}", request)
            assert code == 500, route
            assert json.loads(text) == {
                "ok": False,
                "error": "RuntimeError: daemon said [REDACTED] TOKEN=[REDACTED]",
            }

        def broken(payload: Mapping[str, Any]) -> dict[str, Any]:
            raise RuntimeError("no disk")

        server.builder.handle_pull_image = broken  # type: ignore[method-assign]
        code, text = _request(f"{url}/v1/webhook/pull-image", {"service": "web", "image": "x"})
        assert (code, json.loads(text)["error"]) == (500, "RuntimeError: no disk")

        # The CLI must read this as an answer, not as "bayd is not reachable".
        client = BaydClient(url, bearer_token=BEARER)
        with pytest.raises(BaydClientError) as caught:
            client.apply(first)
        assert caught.value.status_code == 500
    journal = capfd.readouterr().err
    assert "Traceback" in journal
    assert "known-value-1" not in journal


# ── P1-22 to P1-28: builder ─────────────────────────────────────────────────


def _build_manifest(
    manifest_id: str = "mf-build",
    *,
    tag: str = "latest",
    fleet_commit: str = "fleet-1",
    targets: Mapping[str, Mapping[str, Any]] | None = None,
    **kwargs: Any,
) -> HostManifest:
    wanted = targets if targets is not None else {"web": {}}
    projects = [
        {
            "name": name,
            "image": f"{name}:{tag}",
            "build": True,
            "build_target": {
                "repo": "example/web",
                "branch": "main",
                "image_repo": f"ghcr.io/example/{name}",
                **extra,
            },
        }
        for name, extra in wanted.items()
    ]
    return _manifest(manifest_id, *projects, fleet_commit=fleet_commit, **kwargs)


def _push(commit: str = "abcdef123456", **extra: Any) -> dict[str, Any]:
    return {
        "repository": {"full_name": "example/web"},
        "ref": "refs/heads/main",
        "after": commit,
        **extra,
    }


class Runner:
    """A build runner that counts its builds and can fail for some services."""

    def __init__(self) -> None:
        self.built: list[tuple[str, str]] = []
        self.failing: set[str] = set()

    def __call__(self, target: BuildTargetSpec, commit: str) -> str:
        self.built.append((target.service, commit))
        if target.service in self.failing:
            raise RuntimeError("docker build failed")
        return f"{target.image_repo}:{commit}"


@pytest.mark.parametrize("path", ["webhook", "pull-image"])
def test_a_swap_keeps_the_sealed_env_and_the_limits(tmp_path: Path, path: str) -> None:
    box_pub, box_priv = generate_box_keypair()
    box = Box(tmp_path, build_runner=Runner(), box_private_key_b64=box_priv)
    base = _build_manifest(
        secrets={"web": {"DB_PASSWORD": "sealed-value"}}, box_public_key_b64=box_pub
    )
    limits = {"nano_cpus": 1_234_567_891, "shm_size": 268_435_456}
    manifest = replace(base, containers=(replace(base.containers[0], **limits),))
    box.reconciler.apply(manifest)
    if path == "webhook":
        result = box.push(_push())
    else:
        result = box.builder.handle_pull_image({"service": "web", "image": "web:2"})
    assert result["status"] == "deployed"
    spec = box.docker.created_specs["web"]
    assert spec.image != "web:latest"
    assert spec.env == {"DB_PASSWORD": "sealed-value"}
    assert (spec.nano_cpus, spec.shm_size) == (1_234_567_891, 268_435_456)
    assert box.reconciler.plan(manifest)["summary"] == {"NoOp": 1}
    on_disk = (box.config.state_dir / "state.json").read_text() + json.dumps(box.receipt())
    assert "sealed-value" not in on_disk + json.dumps(result)


def test_a_key_that_cannot_decrypt_changes_nothing(tmp_path: Path) -> None:
    box_pub, box_priv = generate_box_keypair()
    box = Box(tmp_path, build_runner=Runner(), box_private_key_b64=box_priv)
    box.reconciler.apply(
        _build_manifest(secrets={"web": {"K": "sealed-value"}}, box_public_key_b64=box_pub)
    )
    box.docker.calls.clear()
    box.reconciler.config = replace(box.config, box_private_key_b64=generate_box_keypair()[1])
    with pytest.raises(SecretDecryptionError):
        box.reconciler._resolve_env_files(box.builder._current_manifest())
    assert box.push(_push())["status"] == "swap_failed"
    pull = box.builder.handle_pull_image({"service": "web", "image": "web:2"})
    assert pull["status"] == "swap_failed"
    assert box.docker.calls == []


@pytest.mark.parametrize(
    ("reference", "repository"),
    [
        ("app", "app"),
        ("app:1", "app"),
        ("ghcr.io/example/app:1.2", "ghcr.io/example/app"),
        ("registry:5000/app", "registry:5000/app"),
        ("registry:5000/app:1", "registry:5000/app"),
        ("ghcr.io/example/app:1@sha256:" + "a" * 64, "ghcr.io/example/app"),
        ("ghcr.io/example/app@sha256:" + "a" * 64, "ghcr.io/example/app"),
    ],
)
def test_image_repository(reference: str, repository: str) -> None:
    assert image_repository(reference) == repository


@pytest.mark.parametrize("reference", ["", "app@evil/repo:1", "app:", "app:a b", "a/"])
def test_image_repository_refuses_what_does_not_parse(reference: str) -> None:
    with pytest.raises(ValueError, match="invalid image"):
        image_repository(reference)


def test_pull_image_accepts_only_the_signed_repositories(tmp_path: Path) -> None:
    pub, priv = generate_signing_keypair()
    config = _config(tmp_path, signing_public_key_b64=pub, require_signed_manifests=True)
    docker = FakeDocker()
    manifest = _build_manifest(signing_private_key_b64=priv)
    with _serving(config, docker) as (url, server):
        server.reconciler.apply(manifest)
        docker.pulled.clear()

        def pull(image: str) -> tuple[int, str]:
            return _request(
                f"{url}/v1/webhook/pull-image", {"service": "web", "image": image}
            )

        for image in ("evil/repo:1", "ghcr.io/example/web-evil:1", "web/evil:1", "web@evil:1"):
            code, text = pull(image)
            assert code == 400, image
            assert json.loads(text)["ok"] is False
        assert docker.pulled == []
        assert docker.containers["web"].image == "web:latest"
        # The repository of the spec image, and the one of its build target.
        for image in ("web:2", "ghcr.io/example/web:3"):
            assert pull(image)[0] == 200, image
            assert docker.containers["web"].image == image


def test_pull_image_without_required_signatures_takes_any_image(tmp_path: Path) -> None:
    box = Box(tmp_path)
    box.reconciler.apply(_manifest("mf-1", _web()))
    result = box.builder.handle_pull_image({"service": "web", "image": "other/repo:1"})
    assert result["status"] == "deployed"


def test_a_redelivery_builds_again_after_a_failure_only(tmp_path: Path) -> None:
    runner = Runner()
    box = Box(tmp_path, build_runner=runner, circuit_breaker_threshold=2)
    box.reconciler.apply(_build_manifest())
    runner.failing.add("web")
    assert box.push(_push(), X_GitHub_Delivery="d-1")["status"] == "build_failed"
    assert box.push(_push(), X_GitHub_Delivery="d-1")["status"] == "build_failed"
    assert box.push(_push(), X_GitHub_Delivery="d-1")["status"] == "circuit_open"
    runner.failing.clear()
    box.builder.reset_circuit_breaker("web")
    assert box.push(_push(), X_GitHub_Delivery="d-1")["status"] == "deployed"
    assert len(runner.built) == 3
    assert box.push(_push(), X_GitHub_Delivery="d-1")["status"] == "duplicate"
    assert len(runner.built) == 3


@pytest.mark.parametrize(
    "raw",
    [
        "example/web",
        "Example/Web.git",
        "git@github.com:example/web.git",
        "ssh://git@github.com:22/example/web.git",
        "https://github.com/example/web.git",
        "https://user:tok@github.com/example/web/",
        "github.com/example/web",
    ],
)
def test_every_spelling_of_a_repository_matches(tmp_path: Path, raw: str) -> None:
    assert normalize_repo(raw) == "example/web"
    box = Box(tmp_path, build_runner=Runner())
    box.reconciler.apply(_build_manifest(targets={"web": {"repo": raw}}))
    assert box.push(_push())["status"] == "deployed"


def test_other_repositories_do_not_match() -> None:
    assert normalize_repo("example/web-2") != "example/web"
    assert normalize_repo("web") == "web"
    assert normalize_repo("group/sub/web") == "group/sub/web"


def test_a_push_builds_every_target_of_the_repository(tmp_path: Path) -> None:
    runner = Runner()
    box = Box(tmp_path, build_runner=runner)
    # ``worker`` is a sibling of ``web`` and has its own build: it must be swapped once.
    box.reconciler.apply(
        _build_manifest(targets={"web": {"siblings": ["worker"]}, "worker": {}})
    )
    box.docker.calls.clear()
    result = box.push(_push("c1"), X_GitHub_Delivery="d-1")
    assert (result["ok"], result["status"]) == (True, "deployed")
    assert [r["service"] for r in result["results"]] == ["web", "worker"]
    assert box.docker.containers["web"].image == "ghcr.io/example/web:c1"
    assert box.docker.containers["worker"].image == "ghcr.io/example/worker:c1"
    assert [name for call, name in box.docker.calls if call == "create"] == ["web", "worker"]
    # One target fails: the redelivery builds that one only.
    runner.built.clear()
    runner.failing.add("worker")
    mixed = box.push(_push("c2"), X_GitHub_Delivery="d-2")
    assert (mixed["ok"], mixed["status"]) == (False, "mixed")
    runner.failing.clear()
    again = box.push(_push("c2"), X_GitHub_Delivery="d-2")
    assert again["ok"] is True
    assert runner.built == [("web", "c2"), ("worker", "c2"), ("worker", "c2")]
    assert box.push(_push("c2"), X_GitHub_Delivery="d-2")["status"] == "duplicate"


def test_each_target_needs_its_own_secret(tmp_path: Path) -> None:
    runner = Runner()
    secrets = {"web": "secret-of-web", "example/web": "secret-of-the-repo"}
    box = Box(tmp_path, build_runner=runner, github_webhook_secrets=secrets)
    box.reconciler.apply(_build_manifest(targets={"web": {}, "worker": {}}))
    with pytest.raises(WebhookAuthError):
        box.push(_push(), secret="wrong", X_GitHub_Delivery="d-1")
    # GitHub sends one delivery ID to both webhooks of the repository.
    first = box.push(_push(), secret="secret-of-web", X_GitHub_Delivery="d-1")
    second = box.push(_push(), secret="secret-of-the-repo", X_GitHub_Delivery="d-1")
    assert (first["service"], first["status"]) == ("web", "deployed")
    assert (second["service"], second["status"]) == ("worker", "deployed")
    assert [service for service, _ in runner.built] == ["web", "worker"]


@pytest.mark.parametrize(
    ("payload", "headers"),
    [
        (_push("0" * 40), {}),
        (_push(deleted=True), {}),
        (_push(), {"X_GitHub_Event": "ping"}),
        (_push(), {"X_GitHub_Event": "pull_request"}),
        ({**_push(), "ref": "refs/heads/other"}, {"X_GitHub_Event": "push"}),
        ({"zen": "Keep it simple."}, {"X_GitHub_Event": "ping"}),
    ],
)
def test_events_that_build_nothing_are_ignored_and_need_a_signature(
    tmp_path: Path, payload: dict[str, Any], headers: dict[str, str]
) -> None:
    runner = Runner()
    box = Box(tmp_path, build_runner=runner)
    box.reconciler.apply(_build_manifest())
    box.docker.calls.clear()
    result = box.push(payload, **headers)
    assert (result["ok"], result["status"]) == (True, "ignored")
    assert (runner.built, box.docker.calls) == ([], [])
    with pytest.raises(WebhookAuthError):
        box.push(payload, secret="wrong", **headers)


def test_a_push_event_header_and_no_header_both_build(tmp_path: Path) -> None:
    box = Box(tmp_path, build_runner=Runner())
    box.reconciler.apply(_build_manifest())
    assert box.push(_push("c1"))["status"] == "deployed"
    assert box.push(_push("c2"), X_GitHub_Event="push")["status"] == "deployed"


def test_a_signature_that_is_not_ascii_is_refused(tmp_path: Path) -> None:
    box = Box(tmp_path, build_runner=Runner())
    box.reconciler.apply(_build_manifest())
    with pytest.raises(WebhookAuthError):
        box.builder.handle_github_webhook(
            {"X-Hub-Signature-256": "sha256=\xe9"}, json.dumps(_push()).encode()
        )


def _hold(box: Box, **push: Any) -> None:
    box.reconciler.apply(_build_manifest("m1", targets={"web": {"held_toml_hash": "old"}}))
    assert box.push(_push("c1", **push))["status"] == "held_build_ready"


def _apply_and_promote(box: Box, manifest: HostManifest) -> list[dict[str, Any]]:
    box.reconciler.apply(manifest)
    return box.builder.reconcile_held_builds(manifest)


def _next_manifest(toml_hash: str, tag: str = "latest") -> HostManifest:
    return _build_manifest(
        f"m-{toml_hash}-{tag}",
        tag=tag,
        fleet_commit="fleet-2",
        targets={"web": {"held_toml_hash": toml_hash}},
    )


def test_an_unrelated_fleet_commit_does_not_release_a_held_build(tmp_path: Path) -> None:
    box = Box(tmp_path, build_runner=Runner())
    _hold(box, toml_hash="new")
    assert _apply_and_promote(box, _next_manifest("old")) == []
    assert box.docker.containers["web"].image == "web:latest"
    assert box.state.load().active_build_epochs["web"]["status"] == "held_build_ready"
    promoted = _apply_and_promote(box, _next_manifest("new"))
    assert [p["status"] for p in promoted] == ["promoted"]
    assert box.docker.containers["web"].image == "ghcr.io/example/web:c1"


def test_a_held_build_without_a_hash_waits_for_the_next_fleet_commit(tmp_path: Path) -> None:
    box = Box(tmp_path, build_runner=Runner())
    _hold(box, bay_toml_changed=True)
    # Not the old hash of the target: that one would match at once.
    assert box.state.load().active_build_epochs["web"]["held_toml_hash"] == ""
    current = _build_manifest("m1", targets={"web": {"held_toml_hash": "old"}})
    assert _apply_and_promote(box, current) == []
    assert [p["status"] for p in _apply_and_promote(box, _next_manifest("x"))] == ["promoted"]


def test_a_failed_apply_releases_no_held_build(tmp_path: Path) -> None:
    docker = FakeDocker()
    with _serving(_config(tmp_path), docker, build_runner=Runner()) as (url, server):
        box = Box(tmp_path, build_runner=Runner())
        box.reconciler, box.builder, box.docker = server.reconciler, server.builder, docker
        _hold(box, toml_hash="new")
        manifest = _next_manifest("new", tag="next").to_dict()
        docker.fail_on_create.add("web")
        code, text = _request(f"{url}/v1/apply", {"manifest": manifest})
        assert (code, json.loads(text)["ok"]) == (200, False)
        epochs = server.reconciler.state.load().active_build_epochs
        assert epochs["web"]["status"] == "held_build_ready"
        docker.fail_on_create.clear()
        code, text = _request(f"{url}/v1/apply", {"manifest": manifest})
        assert json.loads(text)["promoted_held_builds"][0]["status"] == "promoted"


def test_a_promotion_that_fails_does_not_fail_the_apply(tmp_path: Path) -> None:
    box = Box(tmp_path, build_runner=Runner(), circuit_breaker_threshold=2)
    _hold(box, toml_hash="new")
    manifest = _next_manifest("new")
    assert box.reconciler.apply(manifest)["ok"] is True
    box.docker.fail_on_create.add("web")
    for _ in range(2):
        failed = box.builder.reconcile_held_builds(manifest)
        assert [p["status"] for p in failed] == ["promote_failed"]
    # The breaker stops a build that never works from a new try at each apply.
    assert box.builder.reconcile_held_builds(manifest) == []
    assert box.state.load().active_build_epochs["web"]["status"] == "held_build_ready"


def test_a_webhook_uses_the_manifest_that_is_current_under_the_lock(tmp_path: Path) -> None:
    box = Box(tmp_path, build_runner=Runner())
    box.reconciler.apply(_build_manifest("m1"))
    newer = _build_manifest("m2")
    newer = replace(newer, containers=(replace(newer.containers[0], config_hash="new-hash"),))
    results: list[Any] = []

    def change_state_while(action: Callable[[], Any], manifest: HostManifest) -> Any:
        thread = threading.Thread(target=lambda: results.append(action()))
        with box.state.host_lock():
            thread.start()
            time.sleep(0.1)
            with box.state.update() as st:
                st.current_manifest = manifest.to_dict()
        thread.join(10)
        return results.pop()

    assert change_state_while(lambda: box.push(_push()), newer)["status"] == "deployed"
    assert box.docker.containers["web"].config_hash == "new-hash"

    pull = {"service": "web", "image": "web:9"}
    older = replace(newer, containers=(replace(newer.containers[0], config_hash="third"),))
    result = change_state_while(lambda: box.builder.handle_pull_image(pull), older)
    assert result["status"] == "deployed"
    assert box.docker.containers["web"].config_hash == "third"

    # The target is gone by the time the lock is free.
    gone = _build_manifest("m3", targets={"web": {"branch": "release"}})
    assert change_state_while(lambda: box.push(_push("c9")), gone)["status"] == "ignored"
    assert box.docker.containers["web"].image == "web:9"


def test_the_breaker_opens_again_after_its_cool_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = Runner()
    runner.failing.add("web")
    box = Box(
        tmp_path,
        build_runner=runner,
        circuit_breaker_threshold=2,
        circuit_breaker_cooldown_seconds=100,
    )
    box.reconciler.apply(_build_manifest())
    clock = {"now": 1000.0}
    monkeypatch.setattr("bayd.builder.time.time", lambda: clock["now"])

    def push_at(now: float) -> str:
        clock["now"] = now
        return str(box.push(_push())["status"])

    assert [push_at(t) for t in (1000, 1001, 1002)] == [
        "build_failed",
        "build_failed",
        "circuit_open",
    ]
    # A refused call must not move the time: the breaker opened at 1001.
    assert push_at(1100) == "circuit_open"
    assert [push_at(t) for t in (1101, 1102, 1200)] == [
        "build_failed",
        "circuit_open",
        "circuit_open",
    ]
    assert push_at(1201) == "build_failed"


# ── wire format: clients that are out there today ───────────────────────────


def test_the_cli_client_works_with_every_changed_route(tmp_path: Path) -> None:
    pub, priv = generate_signing_keypair()
    box_pub, box_priv = generate_box_keypair()
    config = _config(
        tmp_path,
        authorized_signers={"alice": pub},
        require_signed_manifests=True,
        box_private_key_b64=box_priv,
    )
    docker = FakeDocker()

    def signed(manifest_id: str, tag: str) -> HostManifest:
        unsigned = _manifest(
            manifest_id,
            _web(tag, jobs=[{"name": "clean", "schedule": "daily", "command": "true"}]),
            secrets={"web": {"K": "sealed-value"}},
            box_public_key_b64=box_pub,
        )
        return sign_manifest(unsigned, priv, key_id="alice")

    with _serving(config, docker) as (url, _server):
        client = BaydClient(url, box_name="box-a", bearer_token=BEARER)
        assert client.plan(signed("v1", "1.0"))["summary"] == {"Create": 1}
        events: list[dict[str, Any]] = []
        applied = client.apply(signed("v1", "1.0"), stream_cb=events.append)
        assert (applied["ok"], applied["verified_signer"]) == (True, "alice")
        assert [e["event"] for e in events][-2:] == ["complete", "result"]
        assert client.adopt(signed("v1", "1.0"))["all_zero_restart"] is True
        assert client.apply(signed("v2", "2.0"))["ok"] is True
        assert client.rollback()["rolled_back_to"] == "v1"
        docker.container_logs["web"] = "K=sealed-value"
        assert client.logs("web")["logs"] == "K=[REDACTED]"
        assert client.logs("web", scrub=False)["logs"] == "K=sealed-value"
        other_box = sign_manifest(_manifest("b", _web(), box="box-b"), priv, key_id="alice")
        with pytest.raises(BaydClientError) as caught:
            client.apply(other_box, stream_cb=events.append)
        assert caught.value.status_code == 409


def test_new_settings_have_defaults_and_can_be_set() -> None:
    config = config_from_dict({})
    assert (config.apply_settle_seconds, config.shutdown_grace_seconds) == (3.0, 900.0)
    changed = config_from_dict(
        {
            "apply_settle_seconds": 0,
            "shutdown_grace_seconds": 60,
            "reconciler": {"canary_settle_seconds": 2},
        }
    )
    assert (changed.apply_settle_seconds, changed.shutdown_grace_seconds) == (0.0, 60.0)
    assert changed.reconciler_config.canary_settle_seconds == 2.0


def test_check_manifest_makes_no_docker_call(tmp_path: Path) -> None:
    box = Box(tmp_path)
    with pytest.raises(ManifestRefusedError) as caught:
        box.reconciler.check_manifest(_manifest("mf-b", _web(), box="box-b"))
    assert caught.value.details == {"manifest_box": "box-b", "box": "box-a"}
    assert (box.docker.calls, box.docker.observed) == ([], 0)
