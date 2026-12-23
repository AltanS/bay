"""Regression tests of the 2026-12-23 audit: the v3 client and `bay migrate`.

P1-47 to P1-51 (client), P1-52 and P1-53 (cutover), P2-57 (fleet choice), and
the client or migrate half of P1-19, P1-35 and P1-39.
"""
from __future__ import annotations

import json
import shutil
import socket
import ssl
import subprocess
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from bay_cli import cli, v3_client, v3_migrate
from bay_cli.v3_client import (
    DEFAULT_APPLY_TIMEOUT,
    AutoFallbackClient,
    BaydClient,
    BaydClientError,
    ConnectPhaseError,
    SshBridgeClient,
    is_connect_failure,
    manifest_to_reconcile_bundle,
)
from bay_cli.v3_control import evaluate_plan_policy, init_v3_keys
from bay_reconcile.__main__ import reconcile
from bay_reconcile.bundle import load_bundle
from bay_reconcile.models import ContainerState
from bay_reconcile.receipt import build_receipt
from bay_spec.compiler import compile_box_manifest
from bay_spec.models import HostManifest, PolicySpec
from bay_spec.secrets import generate_box_keypair
from bayd.config import BaydConfig
from bayd.reconciler import HostReconciler
from bayd.state import StateStore
from bayd.telemetry import TelemetryRegistry

runner = CliRunner()


# ── Helpers ─────────────────────────────────────────────────────────────────


class SshBox:
    """A fake ``subprocess.run`` that answers like the box and counts its calls."""

    def __init__(self, answer: Callable[[str, str], dict[str, Any]] | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self.answer = answer or (lambda cmd, stdin: {"ok": True, "changed": True, "results": []})

    def __call__(
        self, argv: list[str], *, input: str = "", **_kw: Any
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append((argv[-1], input))
        out = json.dumps(self.answer(argv[-1], input))
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")


def ssh_client(box: SshBox) -> SshBridgeClient:
    return SshBridgeClient(host="192.0.2.10", box_name="eu", runner=box)


def make_manifest(*projects: Mapping[str, Any], sealed: bool = False, **kw: Any) -> HostManifest:
    pub = generate_box_keypair()[0] if sealed else None
    return compile_box_manifest(
        fleet_name="demo",
        box_name="eu",
        env="production",
        manifest_id=kw.pop("manifest_id", "mf-1"),
        fleet_commit="deadbeef01",
        box_public_key_b64=pub,
        projects=list(projects) or [{"name": "api", "image": "ghcr.io/example/api:1"}],
        **kw,
    )


def closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def http_box(respond: Callable[[BaseHTTPRequestHandler], None]) -> Iterator[str]:
    """A local HTTP server. ``respond`` runs after the request body was read."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            respond(self)

        do_GET = do_POST

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


# ── P1-47: sealed secrets never go missing over SSH ─────────────────────────


@pytest.mark.parametrize("verb", ["plan", "apply"])
def test_ssh_refuses_a_sealed_manifest_before_it_connects(verb: str) -> None:
    manifest = make_manifest(
        {"name": "api", "image": "ghcr.io/example/api:1", "env": {"DB_PASS": "hunter2-value"}},
        sealed=True,
    )
    box = SshBox()
    events: list[dict[str, Any]] = []
    kwargs = {"stream_cb": events.append} if verb == "apply" else {}
    with pytest.raises(BaydClientError) as exc:
        getattr(ssh_client(box), verb)(manifest, **kwargs)
    assert "api" in str(exc.value)
    assert "hunter2-value" not in json.dumps(exc.value.to_dict())
    assert box.calls == [] and events == []


def test_ssh_apply_with_resolved_envs_sends_the_values() -> None:
    manifest = make_manifest(
        {"name": "api", "image": "ghcr.io/example/api:1", "env": {"DB_PASS": "x"}}, sealed=True
    )
    box = SshBox()
    ssh_client(box).apply(manifest, resolved_envs={"api": {"DB_PASS": "x"}})
    assert json.loads(box.calls[0][1])["containers"][0]["env"] == {"DB_PASS": "x"}

    with pytest.raises(BaydClientError):
        ssh_client(box).apply(manifest, resolved_envs={"api": {}})
    assert len(box.calls) == 1


# ── P1-19 (client half): a service `api-2` is not a replica of `api` ────────


def test_bundle_env_of_a_replica_and_of_a_service_with_a_number() -> None:
    def envs(*projects: Mapping[str, Any]) -> dict[str, Any]:
        # ``spec.env`` is empty when a box has a key, so the lookup decides.
        bundle = manifest_to_reconcile_bundle(
            make_manifest(*projects, sealed=True),
            resolved_envs={"api": {"K": "api"}, "web": {"K": "web"}},
        )
        return {c["name"]: c.get("env") or {} for c in bundle["containers"]}

    image = "ghcr.io/example/x:1"
    two_services = envs({"name": "api", "image": image}, {"name": "api-2", "image": image})
    assert two_services == {"api": {"K": "api"}, "api-2": {}}
    # `web-1` is missing, so `web-2` is a name and not a replica.
    assert envs({"name": "web-2", "image": image}) == {"web-2": {}}
    replicas = envs({"name": "web", "image": image, "replicas": 2})
    assert replicas == {"web-1": {"K": "web"}, "web-2": {"K": "web"}}


# ── P1-48: SSH apply only when the request never left ───────────────────────


def _drop(handler: BaseHTTPRequestHandler) -> None:
    handler.connection.shutdown(socket.SHUT_RDWR)
    handler.close_connection = True


@pytest.mark.parametrize("stream", [False, True])
def test_apply_does_not_go_to_ssh_after_bayd_dropped_the_connection(stream: bool) -> None:
    box = SshBox()
    with http_box(_drop) as url:
        auto = AutoFallbackClient(BaydClient(url), ssh_client(box))
        with pytest.raises(BaydClientError) as exc:
            auto.apply(make_manifest(), stream_cb=(lambda ev: None) if stream else None)
    assert exc.value.connect_failed is False
    assert "result is unknown" in str(exc.value)
    assert box.calls == []


def test_apply_does_not_go_to_ssh_when_the_stream_ends_early() -> None:
    def partial(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(200)
        handler.send_header("Content-Length", "1000")
        handler.end_headers()
        handler.wfile.write(b'{"event": "execute"}\n')

    box, events = SshBox(), []
    with http_box(partial) as url:
        auto = AutoFallbackClient(BaydClient(url), ssh_client(box))
        with pytest.raises(BaydClientError, match="result is unknown"):
            auto.apply(make_manifest(), stream_cb=events.append)
    assert events == [{"event": "execute"}] and box.calls == []


def test_apply_goes_to_ssh_when_the_port_is_closed() -> None:
    box = SshBox()
    auto = AutoFallbackClient(BaydClient(f"http://127.0.0.1:{closed_port()}"), ssh_client(box))
    assert auto.apply(make_manifest())["transport"] == "ssh-bridge"
    assert len(box.calls) == 1


@pytest.mark.parametrize(
    ("error", "connect_failed"),
    [
        (ConnectionRefusedError("refused"), True),
        (socket.gaierror("unknown host"), True),
        (TimeoutError("timed out"), True),
        (ssl.SSLCertVerificationError("bad certificate"), False),
    ],
)
def test_only_the_connect_phase_counts_as_connect_failure(
    monkeypatch: pytest.MonkeyPatch, error: OSError, connect_failed: bool
) -> None:
    def fail(*_a: Any, **_k: Any) -> None:
        raise error

    monkeypatch.setattr(socket, "create_connection", fail)
    with pytest.raises(BaydClientError) as exc:
        BaydClient("http://box.example.com:9443").health()
    assert exc.value.connect_failed is connect_failed


def test_a_reset_or_timeout_during_the_send_is_not_a_connect_failure() -> None:
    # urllib wraps a failed send in the same URLError as a failed connect.
    assert not is_connect_failure(urllib.error.URLError(ConnectionResetError("reset")))
    assert not is_connect_failure(urllib.error.URLError(TimeoutError("send timed out")))
    assert is_connect_failure(urllib.error.URLError(ConnectPhaseError("refused")))


def test_an_error_of_the_stream_callback_is_not_a_transport_error() -> None:
    def one_event(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(200)
        handler.end_headers()
        handler.wfile.write(b'{"event": "verify"}\n')

    def closed_pipe(_ev: dict[str, Any]) -> None:
        raise BrokenPipeError("stdout is closed")

    with http_box(one_event) as url, pytest.raises(BrokenPipeError):
        BaydClient(url).apply(make_manifest(), stream_cb=closed_pipe)


# ── P1-49: rollback waits as long as apply ──────────────────────────────────


def test_rollback_uses_the_apply_limit_and_says_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, float]] = []

    def opener(req: urllib.request.Request, *, timeout: float, ssl_context: Any = None) -> Any:
        seen.append((req.selector, timeout))
        raise TimeoutError("timed out")

    monkeypatch.setattr(v3_client, "open_bayd_url", opener)
    client = AutoFallbackClient(BaydClient("http://192.0.2.10:9443", timeout=30.0))
    with pytest.raises(BaydClientError) as exc:
        client.rollback()
    assert seen == [("/v1/rollback", DEFAULT_APPLY_TIMEOUT)]  # one call, no retry
    assert exc.value.timed_out and not exc.value.connect_failed
    assert "result is unknown" in str(exc.value) and "bay v3 status" in str(exc.value)

    with pytest.raises(BaydClientError) as health:
        client.health()
    assert "unknown" not in str(health.value)


# ── P1-50: one policy result for both transports ────────────────────────────


class ReadOnlyDocker:
    def __init__(self, containers: Mapping[str, ContainerState]) -> None:
        self.containers = dict(containers)

    def observe(self, managed_label: str) -> dict[str, ContainerState]:
        del managed_label
        return dict(self.containers)


def running(name: str, config_hash: str, image: str = "ghcr.io/example/x:1") -> ContainerState:
    return ContainerState(
        name=name, exists=True, image=image, config_hash=config_hash, status="running",
        managed=True, image_id="sha256:a", local_image_id="sha256:a",
    )


def test_the_same_plan_over_both_transports_gives_the_same_policy(tmp_path: Path) -> None:
    image = "ghcr.io/example/x:1"
    manifest = make_manifest(
        {"name": "same", "image": image},
        {"name": "new", "image": image},
        {"name": "db", "image": image, "type": "accessory"},
        {"name": "web", "image": image, "zero_downtime": True},
    )
    same = next(c for c in manifest.containers if c.name == "same")
    docker: Any = ReadOnlyDocker(
        {
            "same": running("same", same.config_hash),
            "db": running("db", "old"),
            "web": running("web", "old"),
            "gone": running("gone", "old"),
        }
    )
    config = BaydConfig(state_dir=tmp_path / "state", receipts_dir=tmp_path / "receipts")
    over_http = HostReconciler(
        config, docker, StateStore(config.state_dir), TelemetryRegistry()
    ).plan(manifest, remove_orphans=True)

    def box(_cmd: str, stdin: str) -> dict[str, Any]:
        return dict(reconcile(load_bundle(json.loads(stdin)), docker, plan_only=True)[1])

    over_ssh = ssh_client(SshBox(box)).plan(manifest, remove_orphans=True)

    for key in ("ok", "actions", "summary", "is_noop", "containers", "manifest_id"):
        assert over_ssh[key] == over_http[key], key
    assert {a["kind"] for a in over_ssh["actions"]} == {
        "NoOp", "Create", "Recreate", "CanarySwap", "Remove",
    }
    results = [
        evaluate_plan_policy(
            {"eu": plan}, PolicySpec(), env="production", box_manifests={"eu": manifest}
        )
        for plan in (over_http, over_ssh)
    ]
    assert results[0] == results[1]
    assert results[1]["blast_radius"] == 4 and results[1]["risk"] == "high"


def test_ssh_plan_noop_and_unknown_shapes() -> None:
    manifest = make_manifest()

    def plan(answer: dict[str, Any]) -> dict[str, Any]:
        return ssh_client(SshBox(lambda _c, _i: answer)).plan(manifest)

    noop = {"name": "api", "action": "noop", "reasons": []}
    res = plan({"ok": True, "plan": {"NoOp": 1}, "actions": ["NoOp"], "containers": [noop]})
    assert res["is_noop"] is True and res["summary"] == {"NoOp": 1}

    for containers in (None, [], ["api"], [{**noop, "action": "explode"}], [{"action": "noop"}]):
        with pytest.raises(BaydClientError, match="cannot read"):
            plan({"ok": True, "plan": {}, "actions": [], "containers": containers})

    failed = plan({"ok": False, "error": "invalid bundle"})
    assert failed["ok"] is False and failed["is_noop"] is False and failed["actions"] == []


# ── P1-51: status over SSH says that bayd is down ───────────────────────────


def test_status_fallback_reports_that_bayd_did_not_answer() -> None:
    box = SshBox(lambda _c, _i: {"ok": True, "receipt": None})
    dead = BaydClient(f"http://127.0.0.1:{closed_port()}")
    res = AutoFallbackClient(dead, ssh_client(box)).status(env="production")
    assert res["ok"] is True
    assert res["transport"] == "ssh" and res["bayd_reachable"] is False
    assert "unreachable" in res["bayd_error"]
    # A box that is set to SSH has no daemon to miss.
    assert "bayd_reachable" not in ssh_client(box).status(env="production")


# ── Migrate: a fake box ─────────────────────────────────────────────────────


def write_fleet(path: Path, name: str, boxes: tuple[str, ...] = ("eu", "na")) -> Path:
    path.mkdir(parents=True)
    tables = "".join(f'\n[boxes.{b}]\nenv = "production"\n' for b in boxes)
    (path / "bay.fleet.toml").write_text(
        f'format = 2\nname = "{name}"\ndefault_box = "eu"\n'
        f'default_domain = "example.com"\n{tables}',
        encoding="utf-8",
    )
    return path


def receipt_for(manifest: HostManifest, deployed_at: str, **changes: Any) -> dict[str, Any]:
    rows = [
        {"name": c.name, "image": c.image, "config_hash": c.config_hash}
        for c in manifest.containers
    ]
    meta = {
        "env": "production", "box": "eu", "reconcile_rc": 0, "fleet_commit": "deadbeef01",
        "framework_version": "3.0.0",
    }
    receipt = build_receipt(
        meta=meta, bundle={"containers": rows}, report={"ok": True}, deployed_at=deployed_at
    )
    return {**receipt, **changes}


class FakeBayd:
    """``client(method, path, payload)`` for the migrate module."""

    def __init__(self, manifest: HostManifest, orphans: tuple[str, ...] = ()) -> None:
        self.manifest = manifest
        self.orphans = orphans
        self.calls: list[str] = []
        self.receipt: dict[str, Any] | None = receipt_for(
            manifest, "2026-01-01T00:00:00Z", framework_commit="abc"
        )
        self.on_apply: Callable[[], dict[str, Any]] = self.apply_now
        self.after_polls: tuple[int, dict[str, Any]] | None = None

    def apply_now(self) -> dict[str, Any]:
        self.receipt = receipt_for(self.manifest, "2026-01-02T00:00:00Z")
        return {"ok": True, "receipt_path": "/var/lib/bay/receipts/production.json"}

    def __call__(self, method: str, path: str, payload: Any) -> dict[str, Any]:
        del payload
        route = path.partition("?")[0]
        self.calls.append(f"{method} {route}")
        if route == "/v1/adopt":
            return {
                "ok": True,
                "zero_restart_adopted": [c.name for c in self.manifest.containers],
                "would_recreate": [],
                "unmanaged_or_orphaned": list(self.orphans),
            }
        if route == "/v1/apply":
            return self.on_apply()
        if self.after_polls and self.calls.count("GET /v1/status") > self.after_polls[0]:
            self.receipt = self.after_polls[1]
        # What the bayd of today reports: the ID of the adoption check, not of the apply.
        return {
            "ok": True,
            "receipt": self.receipt,
            "adoption_status": {"manifest_id": self.manifest.manifest_id},
        }


def cutover(fleet: Path, bayd: FakeBayd, **kw: Any) -> v3_migrate.MigrationResult:
    return v3_migrate.cutover_box(
        fleet, "eu", "http://192.0.2.10:9443", client=bayd, manifest=bayd.manifest,
        **{"confirm_timeout": 0.05, "poll_interval": 0.001, **kw},
    )


# ── P1-52: a check of nothing is not a pass ─────────────────────────────────


def test_an_empty_manifest_never_passes(tmp_path: Path) -> None:
    fleet = write_fleet(tmp_path / "fleet", "demo")
    bayd = FakeBayd(replace(make_manifest(), containers=()), orphans=("traefik",))
    report = v3_migrate.verify_zero_restart_adoption(
        bayd.manifest, "http://192.0.2.10:9443", client=bayd, allow_unmanaged=True
    )
    assert report.safe_for_zero_downtime_cutover is False

    res = cutover(fleet, bayd, allow_unmanaged=True, allow_recreate=True)
    assert res.ok is False
    assert "no containers" in str(res.refused_reason) and "traefik" in str(res.refused_reason)
    assert "POST /v1/apply" not in bayd.calls
    assert not (fleet / v3_migrate.STATE_FILE).exists()


def test_a_left_out_container_needs_the_flag(tmp_path: Path) -> None:
    fleet = write_fleet(tmp_path / "fleet", "demo")
    bayd = FakeBayd(make_manifest(), orphans=("other-app",))
    refused = cutover(fleet, bayd, allow_recreate=True)
    assert refused.ok is False and "other-app" in str(refused.refused_reason)
    assert "POST /v1/apply" not in bayd.calls

    accepted = cutover(fleet, bayd, allow_unmanaged=True)
    assert accepted.ok is True
    entry = v3_migrate.load_v3_state(fleet)["boxes"]["eu"]
    assert entry["engine"] == "bayd"
    assert entry["unmanaged_accepted"] == ["other-app"]
    assert entry["allow_recreate_used"] is False


def test_verify_and_cutover_cli_exit_1_and_name_the_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet = write_fleet(tmp_path / "fleet", "demo")
    manifest = make_manifest()
    bayd = FakeBayd(manifest, orphans=("other-app",))
    monkeypatch.setattr(
        v3_migrate,
        "_http_request_json",
        lambda _url, method, path, payload=None, **_kw: bayd(method, path, payload),
    )
    file = tmp_path / "manifest.json"
    file.write_text(manifest.to_json(), encoding="utf-8")
    rest = ["eu", "--endpoint", "http://192.0.2.10:9443", "--manifest", str(file)]

    def run(verb: str, *extra: str) -> Any:
        return runner.invoke(
            cli.app, ["--fleet", str(fleet), "migrate", verb, *rest, *extra], env={"COLUMNS": "300"}
        )

    for verb in ("verify", "cutover"):
        res = run(verb)
        assert res.exit_code == 1 and "other-app" in res.output, res.output
    assert "POST /v1/apply" not in bayd.calls
    assert run("verify", "--allow-unmanaged").exit_code == 0
    assert run("cutover", "--allow-unmanaged").exit_code == 0

    # With no manifest file and no local image, the compiled manifest is empty.
    bayd.manifest = replace(manifest, containers=())
    res = runner.invoke(
        cli.app, ["--fleet", str(fleet), "migrate", "verify", *rest[:3], "--allow-unmanaged"]
    )
    assert res.exit_code == 1, res.output


# ── P1-53: the cutover waits, and records only what the box proves ──────────


def lost_answer() -> dict[str, Any]:
    raise v3_migrate.BaydClientError("read timed out")


def test_cutover_apply_uses_the_apply_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet = write_fleet(tmp_path / "fleet", "demo")
    bayd = FakeBayd(make_manifest())
    seen: dict[str, float] = {}

    def call(_url: str, method: str, path: str, payload: Any = None, **kw: Any) -> dict[str, Any]:
        seen[path.partition("?")[0]] = kw["timeout"]
        return bayd(method, path, payload)

    monkeypatch.setattr(v3_migrate, "_http_request_json", call)
    res = v3_migrate.cutover_box(fleet, "eu", "http://192.0.2.10:9443", manifest=bayd.manifest)
    assert res.ok is True
    assert seen["/v1/apply"] == DEFAULT_APPLY_TIMEOUT and seen["/v1/status"] == 30.0


@pytest.mark.parametrize("with_id", [False, True])
def test_cutover_is_recorded_when_the_receipt_arrives_late(tmp_path: Path, with_id: bool) -> None:
    fleet = write_fleet(tmp_path / "fleet", "demo")
    bayd = FakeBayd(make_manifest())
    bayd.on_apply = lost_answer
    extra = {"manifest_id": "mf-1"} if with_id else {}
    late = receipt_for(bayd.manifest, "2026-01-02T00:00:00Z", **extra)
    bayd.after_polls = (3, late)
    res = cutover(fleet, bayd, confirm_timeout=10.0)
    assert res.ok is True, res.refused_reason
    assert res.warnings and "receipt" in res.warnings[0]
    assert bayd.calls.count("POST /v1/apply") == 1
    assert v3_migrate.box_engine(fleet, "eu") == "bayd"


NEW = "2026-01-02T00:00:00Z"


@pytest.mark.parametrize(
    "changes",
    [
        None,  # the old receipt stays: only `adoption_status` has the manifest ID
        {"framework_commit": "abc"},  # a v2 deploy wrote it
        {"fleet_commit": "0000000000"},
        {"containers": []},
        {"manifest_id": "mf-other"},
    ],
)
def test_an_unknown_result_leaves_the_state_file_alone(
    tmp_path: Path, changes: dict[str, Any] | None
) -> None:
    fleet = write_fleet(tmp_path / "fleet", "demo")
    bayd = FakeBayd(make_manifest())
    bayd.on_apply = lost_answer
    if changes is not None:
        bayd.after_polls = (1, receipt_for(bayd.manifest, NEW, **changes))
    res = cutover(fleet, bayd)
    assert res.ok is False
    assert "unknown" in str(res.refused_reason) and "bay v3 status" in str(res.refused_reason)
    assert bayd.calls.count("POST /v1/apply") == 1
    assert not (fleet / v3_migrate.STATE_FILE).exists()


def test_a_failed_receipt_or_a_refused_apply_is_a_failure(tmp_path: Path) -> None:
    fleet = write_fleet(tmp_path / "fleet", "demo")
    bayd = FakeBayd(make_manifest())
    bayd.on_apply = lost_answer
    bayd.after_polls = (1, receipt_for(bayd.manifest, NEW, result="failed"))
    assert "apply failed on the box" in str(cutover(fleet, bayd).refused_reason)

    def http_403() -> dict[str, Any]:
        raise v3_migrate.BaydClientError("HTTP 403: bad signature", status_code=403)

    refused = FakeBayd(make_manifest())
    refused.on_apply = http_403
    assert "apply failed: HTTP 403" in str(cutover(fleet, refused).refused_reason)
    assert refused.calls.count("GET /v1/status") == 1  # only the read before the apply
    assert not (fleet / v3_migrate.STATE_FILE).exists()


def test_migrate_http_errors_know_if_the_request_left() -> None:
    with pytest.raises(v3_migrate.BaydClientError) as closed:
        v3_migrate._http_request_json(f"http://127.0.0.1:{closed_port()}", "POST", "/v1/apply", {})
    assert closed.value.connect_failed and not closed.value.outcome_unknown
    with http_box(_drop) as url, pytest.raises(v3_migrate.BaydClientError) as dropped:
        v3_migrate._http_request_json(url, "POST", "/v1/apply", {})
    assert dropped.value.outcome_unknown


# ── P2-57: `bay migrate` works on the fleet that it prints ──────────────────


@pytest.fixture()
def two_fleets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """``alpha`` is named by BAY_FLEET_NAME, the current folder is ``beta``."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    alpha = write_fleet(tmp_path / "xdg" / "bay" / "fleets" / "alpha", "alpha")
    beta = write_fleet(tmp_path / "beta", "beta")
    monkeypatch.setenv("BAY_FLEET_NAME", "alpha")
    monkeypatch.chdir(beta)
    return alpha, beta


def tree(path: Path) -> dict[str, bytes]:
    return {str(p.relative_to(path)): p.read_bytes() for p in path.rglob("*") if p.is_file()}


@pytest.mark.parametrize("verb", ["prepare", "cutover", "rollback"])
def test_migrate_changes_only_the_named_fleet(
    two_fleets: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    alpha, beta = two_fleets
    bayd = FakeBayd(make_manifest())
    monkeypatch.setattr(
        v3_migrate,
        "_http_request_json",
        lambda _url, method, path, payload=None, **_kw: bayd(method, path, payload),
    )
    file = tmp_path / "manifest.json"
    file.write_text(bayd.manifest.to_json(), encoding="utf-8")
    extra = ["--endpoint", "http://192.0.2.10:9443", "--manifest", str(file)]
    alpha_before, beta_before = tree(alpha), tree(beta)
    res = runner.invoke(
        cli.app, ["migrate", verb, "eu", "--json", *(extra if verb == "cutover" else [])]
    )
    assert res.exit_code == 0, res.output
    assert "fleet: alpha" in res.stderr
    assert tree(beta) == beta_before
    assert tree(alpha) != alpha_before


def test_migrate_uses_the_fleet_of_bay_toml_and_the_local_flag(
    two_fleets: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _alpha, beta = two_fleets
    monkeypatch.delenv("BAY_FLEET_NAME")
    app_repo = tmp_path / "app"
    app_repo.mkdir()
    (app_repo / "bay.toml").write_text('name = "app"\nfleet = "alpha"\n', encoding="utf-8")
    monkeypatch.chdir(app_repo)
    res = runner.invoke(cli.app, ["migrate", "rollback", "eu", "--json"])
    assert res.exit_code == 0, res.output
    assert not (app_repo / v3_migrate.STATE_FILE).exists()

    res = runner.invoke(cli.app, ["migrate", "status", "--fleet", str(beta), "--json"])
    assert json.loads(res.stdout)["fleet_name"] == "beta"


@pytest.mark.parametrize("verb", ["prepare", "verify", "cutover", "rollback"])
def test_an_unknown_box_exits_1_and_writes_nothing(
    two_fleets: tuple[Path, Path], tmp_path: Path, verb: str
) -> None:
    alpha, _beta = two_fleets
    before = tree(alpha)
    file = tmp_path / "manifest.json"
    file.write_text(make_manifest().to_json(), encoding="utf-8")
    extra = ["--endpoint", f"http://127.0.0.1:{closed_port()}", "--manifest", str(file)]
    res = runner.invoke(
        cli.app,
        ["migrate", verb, "typo", "--json", *(extra if verb in ("verify", "cutover") else [])],
    )
    assert res.exit_code == 1
    doc = json.loads(res.stdout)
    assert doc["ok"] is False and "typo" in doc["error"]
    assert tree(alpha) == before


@pytest.mark.parametrize("verb", ["rollback", "cutover"])
def test_a_corrupt_state_file_is_a_clean_json_error_before_any_call(
    two_fleets: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    alpha, _beta = two_fleets
    (alpha / v3_migrate.STATE_FILE).write_text("{broken", encoding="utf-8")

    def no_network(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise AssertionError("no call may leave")

    monkeypatch.setattr(v3_migrate, "_http_request_json", no_network)
    file = tmp_path / "manifest.json"
    file.write_text(make_manifest().to_json(), encoding="utf-8")
    extra = ["--endpoint", "http://192.0.2.10:9443", "--manifest", str(file)]
    res = runner.invoke(
        cli.app, ["migrate", verb, "eu", "--json", *(extra if verb == "cutover" else [])]
    )
    assert res.exit_code == 1
    assert json.loads(res.stdout)["ok"] is False
    assert (alpha / v3_migrate.STATE_FILE).read_text(encoding="utf-8") == "{broken"


def test_migrate_help_needs_no_fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    for verb in ("preflight", "prepare", "verify", "cutover", "rollback", "status"):
        assert runner.invoke(cli.app, ["migrate", verb, "--help"]).exit_code == 0


# ── P1-39 (migrate half): published public keys stay ────────────────────────


@pytest.mark.parametrize("made_by", ["prepare", "keys init"])
@pytest.mark.parametrize("private_keys", ["deleted", "present"])
def test_prepare_keeps_the_published_keys(tmp_path: Path, made_by: str, private_keys: str) -> None:
    fleet = write_fleet(tmp_path / "fleet", "demo", boxes=("eu",))
    if made_by == "prepare":
        v3_migrate.prepare_box_migration(fleet, "eu")
    else:
        init_v3_keys(fleet)
    if private_keys == "deleted":
        shutil.rmtree(fleet / v3_migrate.KEYS_PRIVATE_DIR)
    published = (fleet / v3_migrate.KEYS_PUBLIC_FILE).read_bytes()

    res = v3_migrate.prepare_box_migration(fleet, "eu")
    assert (fleet / v3_migrate.KEYS_PUBLIC_FILE).read_bytes() == published
    assert res["signing_key_created"] is False and res["box_key_created"] is False
    assert len(res["warnings"]) == (2 if private_keys == "deleted" else 0)
    assert Path(res["box_private_key_path"]).is_file() is (private_keys == "present")
    # The next step must not name a new key: the published one is what the box trusts.
    assert res["box_public_key_b64"] in published.decode()


# ── P1-35 (migrate half): no access rule turns into a public route ──────────


def compiled_routes(tmp_path: Path, access: str) -> list[tuple[str, str]]:
    fleet = write_fleet(tmp_path / "fleet", "demo")
    project = fleet / "projects" / "app"
    project.mkdir(parents=True)
    (project / "bay.toml").write_text(
        f'image = "ghcr.io/example/app:1"\ndomain = "app.example.com"\n{access}', encoding="utf-8"
    )
    manifest = v3_migrate.load_or_compile_manifest(fleet, "eu")
    assert [c.name for c in manifest.containers] == ["app"]
    return [(r.domain, r.access) for r in manifest.traefik_routes]


@pytest.mark.parametrize(
    ("access", "routes"),
    [
        ('[access]\nmode = "public"\n', [("app.example.com", "public")]),
        ('[access]\nmode = "tailnet"\n', [("app.example.com", "tailnet")]),
        ('[access]\nmode = "internal"\n', []),
        (
            '[access]\nmode = "public"\n[deploy.production.access]\nmode = "tailnet"\n',
            [("app.example.com", "tailnet")],
        ),
    ],
)
def test_migrate_keeps_the_access_mode(
    tmp_path: Path, access: str, routes: list[tuple[str, str]]
) -> None:
    assert compiled_routes(tmp_path, access) == routes


@pytest.mark.parametrize(
    "access",
    [
        "",
        '[access]\nmode = "typo"\n',
        '[access]\nmode = "public"\npassword = { users = ["ops"] }\n',
        '[access]\nmode = "tailnet"\n[deploy.production.access]\nopen = ["/health"]\n',
    ],
)
def test_migrate_refuses_access_that_v3_cannot_enforce(tmp_path: Path, access: str) -> None:
    with pytest.raises(ValueError, match="app"):
        compiled_routes(tmp_path, access)
