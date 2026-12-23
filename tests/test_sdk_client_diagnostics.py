"""SdkDockerClient log/inspect reads, their bayd consumers, and PolicySpec empty lists.

bayd looks up ``logs`` and ``inspect_raw`` as optional hooks on its docker
client. The in-memory fakes had both and the real client had neither, so
``/v1/logs`` and crash forensics came back empty in production while every test
passed. These tests drive the real ``SdkDockerClient`` over a stub daemon.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import docker
import pytest

from bay_reconcile.docker_client import DiagnosticDockerClient, DockerClient
from bay_reconcile.sdk_client import SdkDockerClient
from bay_spec.models import HostManifest, PolicySpec
from bay_spec.signing import generate_signing_keypair, sign_manifest, verify_manifest
from bayd.config import BaydConfig
from bayd.forensics import capture_forensics, load_forensic
from bayd.server import create_server

BEARER = "test-bearer-token"


class _Container:
    def __init__(self, *, logs: object = b"", attrs: dict[str, Any] | None = None) -> None:
        self._logs = logs
        self.attrs: dict[str, Any] = attrs if attrs is not None else {}
        self.log_calls: list[dict[str, Any]] = []

    def logs(self, **kwargs: Any) -> object:
        self.log_calls.append(kwargs)
        return self._logs


class _Containers:
    def __init__(self, store: dict[str, _Container]) -> None:
        self._store = store

    def get(self, name: str) -> _Container:
        if name not in self._store:
            raise docker.errors.NotFound(f"No such container: {name}")
        return self._store[name]


class _BrokenContainers:
    def get(self, name: str) -> _Container:
        raise docker.errors.APIError("daemon unavailable")


class _Images:
    def get(self, reference: str) -> object:
        raise docker.errors.ImageNotFound(reference)


class _Daemon:
    def __init__(self, containers: object) -> None:
        self.containers = containers
        self.images = _Images()


def _client(**store: _Container) -> SdkDockerClient:
    return SdkDockerClient(client=_Daemon(_Containers(store)))


def _crashed(logs: object = b"") -> _Container:
    return _Container(
        logs=logs,
        attrs={
            "Name": "/webapp",
            "Image": "sha256:abc",
            "RestartCount": 4,
            "State": {"Status": "exited", "ExitCode": 137, "OOMKilled": True},
            "Config": {
                "Image": "ghcr.io/example/webapp:1.0.0",
                "Labels": {"bay.managed": "true", "com.bay.config-hash": "h1"},
                "Env": ["TOKEN=env-secret-value"],
            },
        },
    )


# ── logs ──────────────────────────────────────────────────────────────────


def test_logs_decodes_bytes() -> None:
    assert _client(web=_Container(logs="grüße\n".encode())).logs("web") == "grüße\n"


def test_logs_accepts_str() -> None:
    assert _client(web=_Container(logs="plain\n")).logs("web") == "plain\n"


def test_logs_replaces_invalid_utf8() -> None:
    assert _client(web=_Container(logs=b"ok \xff end")).logs("web") == "ok \ufffd end"


def test_logs_forwards_tail_and_defaults_to_200() -> None:
    ctr = _Container()
    client = _client(web=ctr)
    client.logs("web")
    client.logs("web", tail=7)
    assert ctr.log_calls == [{"tail": 200}, {"tail": 7}]


def test_logs_raises_on_a_missing_container() -> None:
    with pytest.raises(docker.errors.NotFound):
        _client().logs("gone")


# ── inspect_raw ───────────────────────────────────────────────────────────


def test_inspect_raw_returns_a_copy_of_attrs() -> None:
    ctr = _crashed()
    raw = _client(web=ctr).inspect_raw("web")
    assert raw == ctr.attrs
    raw["State"] = "changed"
    assert ctr.attrs["State"]["ExitCode"] == 137


def test_inspect_raw_is_empty_on_a_missing_container() -> None:
    assert _client().inspect_raw("gone") == {}


def test_inspect_raw_does_not_swallow_other_daemon_errors() -> None:
    client = SdkDockerClient(client=_Daemon(_BrokenContainers()))
    with pytest.raises(docker.errors.APIError):
        client.inspect_raw("web")


# ── protocol ──────────────────────────────────────────────────────────────


def test_sdk_client_satisfies_the_diagnostic_protocol() -> None:
    client: DiagnosticDockerClient = _client()
    assert isinstance(client, DiagnosticDockerClient)


def test_diagnostic_reads_are_not_required_of_a_plain_docker_client() -> None:
    assert not hasattr(DockerClient, "logs")
    assert not hasattr(DockerClient, "inspect_raw")


# ── bayd forensics ────────────────────────────────────────────────────────


def test_capture_forensics_reads_real_diagnostics(tmp_path: Path) -> None:
    ctr = _crashed(b"boot\nAPI_TOKEN=leaky-value\nuser bob@example.com\nfatal \xff\n")
    bundle = capture_forensics(
        _client(webapp=ctr),
        "webapp",
        "canary unhealthy",
        "abc123",
        log_lines=50,
        forensics_dir=tmp_path,
    )
    assert bundle.exit_code == 137
    assert bundle.oom_killed is True
    assert bundle.restart_count == 4
    assert bundle.status == "exited"
    assert bundle.config_hash == "h1"
    assert ctr.log_calls == [{"tail": 50}]
    assert bundle.log_tail.splitlines() == [
        "boot",
        "API_TOKEN=[REDACTED]",
        "user [REDACTED_EMAIL]",
        "fatal \ufffd",
    ]
    # The raw attrs carry the container env; none of it may reach the bundle on disk.
    persisted = (tmp_path / f"{bundle.bundle_id}.json").read_text(encoding="utf-8")
    assert "env-secret-value" not in persisted
    assert "leaky-value" not in persisted
    assert load_forensic(tmp_path, bundle.bundle_id) == bundle


def test_capture_forensics_survives_a_missing_container() -> None:
    bundle = capture_forensics(_client(), "gone", "create failed", "abc123")
    assert (bundle.status, bundle.exit_code, bundle.oom_killed) == (None, None, False)
    assert bundle.log_tail == ""


# ── bayd /v1/logs ─────────────────────────────────────────────────────────


@pytest.fixture
def logs_url(tmp_path: Path) -> Iterator[str]:
    cfg = BaydConfig(
        listen_host="127.0.0.1",
        listen_port=0,
        state_dir=tmp_path / "state",
        bearer_token=BEARER,
    )
    client = _client(webapp=_Container(logs=b"up\nAPI_TOKEN=leaky-value\n"))
    server = create_server(cfg, docker_client=client)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1/logs"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _get(url: str) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {BEARER}"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as err:
        with err:
            return err.code, json.loads(err.read())


def test_logs_route_serves_real_container_logs(logs_url: str) -> None:
    code, body = _get(f"{logs_url}/webapp?tail=10&scrub=1")
    assert code == 200
    assert body["logs"] == "up\nAPI_TOKEN=[REDACTED]\n"


def test_logs_route_answers_404_for_a_missing_container(logs_url: str) -> None:
    code, body = _get(f"{logs_url}/gone")
    assert code == 404
    assert body["ok"] is False
    assert "gone" in body["error"]


# ── PolicySpec.from_dict ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({}, ("low",)),
        ({"auto_allowed_risks": None}, ("low",)),
        ({"auto_allowed_risks": []}, ()),
        ({"auto_allowed_risks": ()}, ()),
        ({"auto_allowed_risks": ["low", "medium"]}, ("low", "medium")),
    ],
)
def test_policy_auto_allowed_risks(data: dict[str, Any], expected: tuple[str, ...]) -> None:
    assert PolicySpec.from_dict(data).auto_allowed_risks == expected


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({}, ("high", "critical")),
        ({"require_human_approval": None}, ("high", "critical")),
        ({"require_human_approval": []}, ()),
        ({"require_human_approval": ["medium"]}, ("medium",)),
    ],
)
def test_policy_require_human_approval(data: dict[str, Any], expected: tuple[str, ...]) -> None:
    assert PolicySpec.from_dict(data).require_human_approval == expected


def test_signed_manifest_with_empty_policy_lists_still_verifies_after_transport() -> None:
    public_key, private_key = generate_signing_keypair()
    policy = PolicySpec(auto_allowed_risks=(), require_human_approval=())
    signed = sign_manifest(HostManifest(policy=policy), private_key, "test-signer")
    received = HostManifest.from_json(signed.to_json())
    assert received.policy == policy
    assert verify_manifest(received, public_key)
