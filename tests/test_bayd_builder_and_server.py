"""Tests for HostBuilder (HMAC, circuit breaker, M123/01 held builds) and BaydHTTPServer."""
from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import threading
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from bay_reconcile.models import ReconcilerConfig
from bay_spec import (
    BuildTargetSpec,
    compile_box_manifest,
    generate_signing_keypair,
)
from bayd import (
    BaydConfig,
    HostBuilder,
    HostReconciler,
    StateStore,
    TelemetryRegistry,
    WebhookAuthError,
    create_server,
    verify_github_signature,
)
from bayd.__main__ import _parse_listen
from bayd.__main__ import main as bayd_main


def _load_fake_docker_client_cls():
    path = Path(__file__).resolve().parent / "test_bayd_reconciler_and_forensics.py"
    spec = importlib.util.spec_from_file_location("_bayd_fake_docker_helper", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.FakeDockerClient


FakeDockerClient = _load_fake_docker_client_cls()


def _fake_build(target: BuildTargetSpec, commit: str) -> str:
    """Stands in for a build runner: bayd has none of its own."""
    return f"{target.image_repo}:{commit[:12]}"


def _github_sig(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _http_request(
    base_url: str,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=body,
        headers=headers or {},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()


def _make_build_manifest(
    *,
    fleet_commit: str = "fleet-100",
    held_toml_hash: str = "toml-hash-v1",
    manifest_id: str = "mf-build-1",
    signing_private_key_b64: str | None = None,
) -> Any:
    return compile_box_manifest(
        fleet_name="demo",
        box_name="eu1",
        env="prod",
        fleet_commit=fleet_commit,
        manifest_id=manifest_id,
        signing_private_key_b64=signing_private_key_b64,
        projects=[
            {
                "name": "webapp",
                "image": "ghcr.io/example/webapp:latest",
                "domain": "app.example.com",
                "port": 8080,
                "zero_downtime": True,
                "build": True,
                "build_target": {
                    "repo": "example/webapp",
                    "branch": "main",
                    "image_repo": "ghcr.io/example/webapp",
                    "held_toml_hash": held_toml_hash,
                    "siblings": ["webapp-worker"],
                    "webhook_secret_ref": "webapp",
                    "zero_downtime": True,
                },
            },
            {
                "name": "webapp-worker",
                "image": "ghcr.io/example/webapp:latest",
                "zero_downtime": False,
                "build": True,
            },
        ],
    )


def test_host_builder_hmac_dedup_siblings_and_circuit_breaker(tmp_path: Path) -> None:
    secret = "demo-webhook-secret"
    assert verify_github_signature(b"{}", _github_sig(b"{}", secret), secret) is True
    assert verify_github_signature(b"{}", "sha256=deadbeef", secret) is False
    assert verify_github_signature(b"{}", "", secret) is False

    cfg = BaydConfig(
        box_name="eu1",
        env="prod",
        state_dir=tmp_path / "state",
        receipts_dir=tmp_path / "receipts",
        forensics_dir=tmp_path / "forensics",
        github_webhook_secrets={"webapp": secret},
        circuit_breaker_threshold=2,
        circuit_breaker_cooldown_seconds=600,
        reconciler_config=ReconcilerConfig(healthcheck_timeout=0.05, healthcheck_poll=0.01),
    )
    client = FakeDockerClient()
    state = StateStore(cfg.state_dir)
    telemetry = TelemetryRegistry()
    reconciler = HostReconciler(cfg, client, state, telemetry)
    reconciler.apply(_make_build_manifest())

    should_fail = {"flag": False}

    def runner(target: BuildTargetSpec, commit: str) -> str:
        if should_fail["flag"]:
            raise RuntimeError("docker build failed")
        return f"{target.image_repo}:{commit[:12]}"

    builder = HostBuilder(cfg, reconciler, state, telemetry, build_runner=runner)

    payload = json.dumps(
        {
            "repository": {"full_name": "example/webapp"},
            "ref": "refs/heads/main",
            "after": "abcdef123456",
            "toml_hash": "toml-hash-v1",
        }
    ).encode("utf-8")

    # Invalid HMAC rejected fail-closed
    with pytest.raises(WebhookAuthError):
        builder.handle_github_webhook(
            {"X-GitHub-Delivery": "deliv-bad", "X-Hub-Signature-256": "sha256=wrong"},
            payload,
        )

    # Valid webhook builds and swaps both webapp AND sibling webapp-worker
    valid_headers = {
        "X-GitHub-Delivery": "deliv-1",
        "X-Hub-Signature-256": _github_sig(payload, secret),
    }
    res = builder.handle_github_webhook(valid_headers, payload)
    assert res["ok"] is True
    assert res["status"] == "deployed"
    assert [s["name"] for s in res["swapped"]] == ["webapp", "webapp-worker"]
    assert client.containers["webapp"].image == "ghcr.io/example/webapp:abcdef123456"
    assert client.containers["webapp-worker"].image == "ghcr.io/example/webapp:abcdef123456"

    # Duplicate X-GitHub-Delivery is deduplicated cleanly
    dup = builder.handle_github_webhook(valid_headers, payload)
    assert dup["ok"] is True
    assert dup["status"] == "duplicate"

    # Circuit breaker opens after 2 consecutive build failures
    should_fail["flag"] = True
    for i in range(2):
        hdrs = {
            "X-GitHub-Delivery": f"deliv-fail-{i}",
            "X-Hub-Signature-256": _github_sig(payload, secret),
        }
        fail_res = builder.handle_github_webhook(hdrs, payload)
        assert fail_res["ok"] is False
        assert fail_res["status"] == "build_failed"

    # Third attempt is blocked immediately by open circuit breaker
    blocked = builder.handle_github_webhook(
        {
            "X-GitHub-Delivery": "deliv-fail-3",
            "X-Hub-Signature-256": _github_sig(payload, secret),
        },
        payload,
    )
    assert blocked["ok"] is False
    assert blocked["status"] == "circuit_open"

    # Resetting breaker allows builds again
    should_fail["flag"] = False
    builder.reset_circuit_breaker("webapp")
    recovered = builder.handle_github_webhook(
        {
            "X-GitHub-Delivery": "deliv-recover",
            "X-Hub-Signature-256": _github_sig(payload, secret),
        },
        payload,
    )
    assert recovered["ok"] is True
    assert recovered["status"] == "deployed"


def test_host_builder_m123_01_held_build_race_auto_promotes(tmp_path: Path) -> None:
    secret = "demo-webhook-secret"
    cfg = BaydConfig(
        box_name="eu1",
        env="prod",
        state_dir=tmp_path / "state",
        receipts_dir=tmp_path / "receipts",
        forensics_dir=tmp_path / "forensics",
        github_webhook_secrets={"webapp": secret},
        reconciler_config=ReconcilerConfig(healthcheck_timeout=0.05, healthcheck_poll=0.01),
    )
    client = FakeDockerClient()
    state = StateStore(cfg.state_dir)
    telemetry = TelemetryRegistry()
    reconciler = HostReconciler(cfg, client, state, telemetry)
    reconciler.apply(_make_build_manifest(fleet_commit="fleet-100", held_toml_hash="toml-hash-v1"))
    builder = HostBuilder(cfg, reconciler, state, telemetry, build_runner=_fake_build)

    # Push arrives with a changed bay.toml hash BEFORE fleet manifest catches up
    held_payload = json.dumps(
        {
            "repository": {"full_name": "example/webapp"},
            "ref": "refs/heads/main",
            "after": "fedcba654321",
            "toml_hash": "toml-hash-v2",
        }
    ).encode("utf-8")
    res = builder.handle_github_webhook(
        {
            "X-GitHub-Delivery": "deliv-held-1",
            "X-Hub-Signature-256": _github_sig(held_payload, secret),
        },
        held_payload,
    )
    assert res["ok"] is True
    assert res["status"] == "held_build_ready"
    assert res["built_commit"] == "fedcba654321"
    assert res["built_image"] == "ghcr.io/example/webapp:fedcba654321"
    # Running container was NOT swapped prematurely
    assert client.containers["webapp"].image == "ghcr.io/example/webapp:latest"

    # Now fleet manifest catches up with toml-hash-v2 -> reconcile_held_builds auto-promotes!
    updated_manifest = _make_build_manifest(
        fleet_commit="fleet-200",
        held_toml_hash="toml-hash-v2",
        manifest_id="mf-build-2",
    )
    reconciler.apply(updated_manifest)
    promoted = builder.reconcile_held_builds(updated_manifest)
    assert len(promoted) == 1
    assert promoted[0]["service"] == "webapp"
    assert promoted[0]["status"] == "promoted"
    assert client.containers["webapp"].image == "ghcr.io/example/webapp:fedcba654321"
    assert state.load().active_build_epochs["webapp"]["status"] == "synced"


def test_bayd_http_server_live_loopback_end_to_end(tmp_path: Path) -> None:
    sign_pub, sign_priv = generate_signing_keypair()
    webhook_secret = "demo-gh-secret"
    bearer = "demo-bearer-token"

    cfg = BaydConfig(
        listen_host="127.0.0.1",
        listen_port=0,  # OS assigns an ephemeral loopback port
        box_name="eu1",
        env="prod",
        state_dir=tmp_path / "state",
        receipts_dir=tmp_path / "receipts",
        forensics_dir=tmp_path / "forensics",
        env_dir=tmp_path / "env",
        config_dir=tmp_path / "config",
        signing_public_key_b64=sign_pub,
        require_signed_manifests=True,
        bearer_token=bearer,
        allowed_tailnet_devices=("controller-node-1",),
        github_webhook_secrets={"webapp": webhook_secret},
        reconciler_config=ReconcilerConfig(healthcheck_timeout=0.05, healthcheck_poll=0.01),
    )
    client = FakeDockerClient()
    client.container_logs["webapp"] = (
        "boot ok\nTOKEN=secret-tok-xyz\nemail=bob@example.com\n"
    )
    server = create_server(cfg, docker_client=client, build_runner=_fake_build)
    port = server.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        # 1. /v1/health responds without auth
        code, _, raw = _http_request(base_url, "GET", "/v1/health")
        assert code == 200
        assert json.loads(raw)["status"] == "healthy"

        # 2. Missing auth -> 401; wrong bearer or unknown tailnet device -> 403
        code, _, _ = _http_request(base_url, "GET", "/v1/status")
        assert code == 401
        code, _, _ = _http_request(
            base_url, "GET", "/v1/status", headers={"Authorization": "Bearer wrong-token"}
        )
        assert code == 403
        code, _, _ = _http_request(
            base_url, "GET", "/v1/status", headers={"X-Tailnet-Device": "untrusted-laptop"}
        )
        assert code == 403

        # 3. Valid Tailnet allowlist device works
        tailnet_hdrs = {"X-Tailnet-Device": "controller-node-1"}
        code, _, raw = _http_request(base_url, "GET", "/v1/status", headers=tailnet_hdrs)
        assert code == 200
        assert json.loads(raw)["bayd_version"] == "3.0.0"

        # 4. Valid bearer token works for /v1/plan and /v1/apply (including NDJSON streaming)
        auth_hdrs = {
            "Authorization": f"Bearer {bearer}",
            "Content-Type": "application/json",
        }
        manifest = _make_build_manifest(signing_private_key_b64=sign_priv)
        body = json.dumps(manifest.to_dict()).encode("utf-8")

        # Tampered manifest rejected with 403
        tampered = json.dumps(replace(manifest, box_name="tampered").to_dict()).encode("utf-8")
        code, _, _ = _http_request(base_url, "POST", "/v1/plan", headers=auth_hdrs, body=tampered)
        assert code == 403

        # Plan succeeds
        code, _, raw = _http_request(base_url, "POST", "/v1/plan", headers=auth_hdrs, body=body)
        assert code == 200
        assert json.loads(raw)["summary"] == {"Create": 2}

        # Apply with Accept: application/x-ndjson streams events + final result
        stream_hdrs = {**auth_hdrs, "Accept": "application/x-ndjson"}
        code, resp_hdrs, raw = _http_request(
            base_url, "POST", "/v1/apply", headers=stream_hdrs, body=body
        )
        assert code == 200
        assert "application/x-ndjson" in resp_hdrs.get("Content-Type", "")
        ndjson_lines = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line]
        event_names = [line["event"] for line in ndjson_lines]
        assert "verify" in event_names
        assert event_names[-1] == "result"
        assert ndjson_lines[-1]["data"]["ok"] is True

        # 5. /v1/traefik/config serves compiled Traefik v3 provider JSON
        code, _, raw = _http_request(base_url, "GET", "/v1/traefik/config", headers=auth_hdrs)
        assert code == 200
        tcfg = json.loads(raw)
        assert "webapp-router" in tcfg["http"]["routers"]

        # 6. /v1/adopt verifies zero-restart NoOp adoption
        code, _, raw = _http_request(base_url, "POST", "/v1/adopt", headers=auth_hdrs, body=body)
        assert code == 200
        adopt = json.loads(raw)
        assert adopt["all_zero_restart"] is True
        assert adopt["zero_restart_adopted"] == ["webapp", "webapp-worker"]

        # 7. /v1/logs/<service>?scrub=1 redacts secrets & emails
        code, _, raw = _http_request(
            base_url, "GET", "/v1/logs/webapp?scrub=1", headers=auth_hdrs
        )
        assert code == 200
        logs_resp = json.loads(raw)
        assert logs_resp["scrubbed"] is True
        assert "secret-tok-xyz" not in logs_resp["logs"]
        assert "bob@example.com" not in logs_resp["logs"]

        # 8. /v1/webhook/pull-image swaps service image
        pull_body = json.dumps(
            {"service": "webapp", "image": "ghcr.io/example/webapp:9.9.9", "commit": "123456abcdef"}
        ).encode("utf-8")
        code, _, raw = _http_request(
            base_url, "POST", "/v1/webhook/pull-image", headers=auth_hdrs, body=pull_body
        )
        assert code == 200
        assert json.loads(raw)["status"] == "deployed"
        assert client.containers["webapp"].image == "ghcr.io/example/webapp:9.9.9"

        # 9. /v1/webhook/github authenticates via HMAC-SHA256 (no bearer needed)
        gh_body = json.dumps(
            {
                "repository": {"full_name": "example/webapp"},
                "ref": "refs/heads/main",
                "after": "999999abcdef",
                "toml_hash": "toml-hash-v1",
            }
        ).encode("utf-8")
        code, _, _ = _http_request(
            base_url,
            "POST",
            "/v1/webhook/github",
            headers={"X-Hub-Signature-256": "sha256=bad"},
            body=gh_body,
        )
        assert code == 403
        code, _, raw = _http_request(
            base_url,
            "POST",
            "/v1/webhook/github",
            headers={
                "X-GitHub-Delivery": "http-deliv-1",
                "X-Hub-Signature-256": _github_sig(gh_body, webhook_secret),
            },
            body=gh_body,
        )
        assert code == 200
        assert json.loads(raw)["status"] == "deployed"

        # 10. Trigger a crash to test /v1/forensics and /v1/forensics/<id>
        client.fail_on_create.add("crashy-http")
        crash_manifest = compile_box_manifest(
            fleet_name="demo",
            box_name="eu1",
            env="prod",
            manifest_id="mf-crash-http",
            signing_private_key_b64=sign_priv,
            projects=[{"name": "crashy-http", "image": "ghcr.io/example/crashy:1.0"}],
        )
        code, _, raw = _http_request(
            base_url,
            "POST",
            "/v1/apply",
            headers=auth_hdrs,
            body=json.dumps(crash_manifest.to_dict()).encode("utf-8"),
        )
        assert code == 200
        assert json.loads(raw)["ok"] is False

        code, _, raw = _http_request(base_url, "GET", "/v1/forensics", headers=auth_hdrs)
        assert code == 200
        flist = json.loads(raw)["forensics"]
        assert len(flist) == 1
        bid = flist[0]["bundle_id"]

        code, _, raw = _http_request(base_url, "GET", f"/v1/forensics/{bid}", headers=auth_hdrs)
        assert code == 200
        assert json.loads(raw)["forensic"]["container_name"] == "crashy-http"

        # 11. /metrics exports Prometheus text
        code, resp_hdrs, raw = _http_request(base_url, "GET", "/metrics", headers=auth_hdrs)
        assert code == 200
        assert "text/plain" in resp_hdrs.get("Content-Type", "")
        metrics_text = raw.decode("utf-8")
        assert "bayd_deploys_total" in metrics_text
        assert "bayd_forensic_bundles_total 1" in metrics_text
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_bayd_cli_helpers() -> None:
    assert _parse_listen("127.0.0.1:9443") == ("127.0.0.1", 9443)
    assert _parse_listen("[::1]:9443") == ("::1", 9443)
    with pytest.raises(ValueError):
        _parse_listen("no-port")
    assert bayd_main(["--version"]) == 0
