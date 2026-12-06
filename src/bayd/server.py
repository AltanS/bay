"""HTTP API server for ``bayd`` (ThreadingHTTPServer + auth + NDJSON streaming)."""
from __future__ import annotations

import hmac
import json
import re
from collections.abc import Mapping
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from bay_reconcile.docker_client import DockerClient
from bay_spec.models import HostManifest
from bay_spec.secrets import SecretDecryptionError

from .builder import BuildRunner, HostBuilder, WebhookAuthError
from .config import BaydConfig
from .forensics import list_forensics, load_forensic, scrub_logs
from .reconciler import BAYD_VERSION, HostHooks, HostReconciler, SignatureVerificationError
from .state import StateStore
from .telemetry import TelemetryRegistry

_MAX_BODY_BYTES = 16 * 1024 * 1024  # 16 MiB
_SAFE_SERVICE_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


class BaydHTTPServer(ThreadingHTTPServer):
    """Multi-threaded HTTP server hosting the Bay v3 daemon API."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        config: BaydConfig,
        reconciler: HostReconciler,
        builder: HostBuilder,
        telemetry: TelemetryRegistry,
    ) -> None:
        self.bayd_config = config
        self.reconciler = reconciler
        self.builder = builder
        self.telemetry = telemetry
        super().__init__(server_address, BaydRequestHandler)


class BaydRequestHandler(BaseHTTPRequestHandler):
    """HTTP request dispatcher with fail-closed auth and NDJSON streaming."""

    protocol_version = "HTTP/1.1"

    @property
    def bayd_server(self) -> BaydHTTPServer:
        assert isinstance(self.server, BaydHTTPServer)
        return self.server

    def log_message(self, format: str, *args: object) -> None:
        # Suppress noisy stderr access logs during embedded/test runs;
        # telemetry and structured responses carry observability.
        del format, args

    def _send_json(self, status: int, payload: Any) -> None:
        body = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, status: int, body_text: str, content_type: str) -> None:
        body = body_text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> bytes:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return b""
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("invalid Content-Length header") from exc
        if length < 0 or length > _MAX_BODY_BYTES:
            raise ValueError(f"request body size {length} out of bounds")
        return self.rfile.read(length) if length > 0 else b""

    def _read_json_body(self) -> dict[str, Any]:
        raw = self._read_body()
        if not raw.strip():
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError("invalid JSON request body") from exc
        if not isinstance(parsed, Mapping):
            raise ValueError("JSON request body must be an object")
        return dict(parsed)

    def _check_auth(self) -> tuple[bool, int, str]:
        """Fail-closed auth: Tailnet X-Tailnet-Device allowlist OR bearer token."""
        cfg = self.bayd_server.bayd_config
        if (
            cfg.allow_insecure_no_auth
            and not cfg.bearer_token
            and not cfg.allowed_tailnet_devices
        ):
            return True, 200, ""

        tailnet_device = (self.headers.get("X-Tailnet-Device") or "").strip()
        auth_header = (self.headers.get("Authorization") or "").strip()

        if tailnet_device:
            if cfg.allowed_tailnet_devices and tailnet_device in cfg.allowed_tailnet_devices:
                return True, 200, ""
            if not auth_header:
                return False, HTTPStatus.FORBIDDEN, "tailnet device not in allowlist"

        if auth_header:
            if not auth_header.startswith("Bearer "):
                return False, HTTPStatus.UNAUTHORIZED, "invalid Authorization scheme"
            provided = auth_header[len("Bearer ") :].strip()
            if cfg.bearer_token and hmac.compare_digest(provided, cfg.bearer_token):
                return True, 200, ""
            return False, HTTPStatus.FORBIDDEN, "invalid bearer token"

        return False, HTTPStatus.UNAUTHORIZED, "authentication required"

    def _require_auth(self) -> bool:
        ok, status, reason = self._check_auth()
        if not ok:
            self._send_json(status, {"ok": False, "error": reason})
            return False
        return True

    def _parse_manifest_from_body(self, body: Mapping[str, Any]) -> tuple[HostManifest, bool]:
        raw_manifest = body.get("manifest") if "manifest" in body else body
        if not isinstance(raw_manifest, Mapping):
            raise ValueError("request body must contain a manifest object")
        manifest = HostManifest.from_dict(raw_manifest)
        remove_orphans = bool(body.get("remove_orphans", False))
        return manifest, remove_orphans

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)

        if path == "/v1/health":
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "status": "healthy",
                    "version": BAYD_VERSION,
                    "box": self.bayd_server.bayd_config.box_name,
                },
            )
            return

        if not self._require_auth():
            return

        if path == "/metrics":
            self._send_text(
                HTTPStatus.OK,
                self.bayd_server.telemetry.render_prometheus(),
                "text/plain; version=0.0.4; charset=utf-8",
            )
            return

        if path == "/v1/status":
            env_vals = query.get("env")
            env = env_vals[0] if env_vals else None
            self._send_json(HTTPStatus.OK, self.bayd_server.reconciler.inspect(env=env))
            return

        if path == "/v1/traefik/config":
            self._send_json(HTTPStatus.OK, self.bayd_server.reconciler.get_traefik_config())
            return

        if path == "/v1/forensics":
            bundles = list_forensics(self.bayd_server.bayd_config.forensics_dir)
            self._send_json(HTTPStatus.OK, {"ok": True, "forensics": bundles})
            return

        if path.startswith("/v1/forensics/"):
            bundle_id = unquote(path[len("/v1/forensics/") :])
            try:
                bundle = load_forensic(self.bayd_server.bayd_config.forensics_dir, bundle_id)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return
            if bundle is None:
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"ok": False, "error": f"forensic bundle {bundle_id!r} not found"},
                )
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "forensic": bundle.to_dict()})
            return

        if path.startswith("/v1/logs/"):
            service = unquote(path[len("/v1/logs/") :])
            if not service or not _SAFE_SERVICE_RE.match(service) or ".." in service:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": f"invalid service name {service!r}"},
                )
                return
            scrub_param = (query.get("scrub") or ["0"])[0].lower()
            scrub = scrub_param in ("1", "true", "yes")
            tail_param = (query.get("tail") or [str(self.bayd_server.bayd_config.max_log_lines)])[0]
            try:
                tail = max(1, min(5000, int(tail_param)))
            except ValueError:
                tail = self.bayd_server.bayd_config.max_log_lines
            logs_fn = getattr(self.bayd_server.reconciler.docker_client, "logs", None)
            raw_logs = ""
            if callable(logs_fn):
                try:
                    fetched = logs_fn(service, tail=tail)
                    raw_logs = (
                        fetched.decode("utf-8", errors="replace")
                        if isinstance(fetched, bytes)
                        else str(fetched)
                    )
                except Exception as exc:  # noqa: BLE001
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"ok": False, "error": f"unable to read logs for {service!r}: {exc}"},
                    )
                    return
            rendered = scrub_logs(raw_logs) if scrub else raw_logs
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "service": service,
                    "scrubbed": scrub,
                    "tail": tail,
                    "logs": rendered,
                },
            )
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"unknown route {path!r}"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        # GitHub webhook authenticates via HMAC-SHA256 inside HostBuilder
        if path == "/v1/webhook/github":
            try:
                raw_body = self._read_body()
                hdrs = {k: v for k, v in self.headers.items()}
                result = self.bayd_server.builder.handle_github_webhook(hdrs, raw_body)
                status = HTTPStatus.OK if result.get("ok") else HTTPStatus.CONFLICT
                self._send_json(status, result)
            except WebhookAuthError as exc:
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)})
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return

        if not self._require_auth():
            return

        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return

        if path == "/v1/plan":
            try:
                manifest, remove_orphans = self._parse_manifest_from_body(body)
                result = self.bayd_server.reconciler.plan(
                    manifest, remove_orphans=remove_orphans
                )
                self._send_json(HTTPStatus.OK, result)
            except SignatureVerificationError as exc:
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)})
            except (SecretDecryptionError, ValueError, KeyError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return

        if path == "/v1/apply":
            accept = (self.headers.get("Accept") or "").lower()
            wants_ndjson = "application/x-ndjson" in accept
            try:
                manifest, remove_orphans = self._parse_manifest_from_body(body)
            except (ValueError, KeyError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if wants_ndjson:
                self._handle_apply_streaming(manifest, remove_orphans=remove_orphans)
                return

            try:
                result = self.bayd_server.reconciler.apply(
                    manifest, remove_orphans=remove_orphans
                )
                promoted = self.bayd_server.builder.reconcile_held_builds(manifest)
                if promoted:
                    result["promoted_held_builds"] = promoted
                self._send_json(HTTPStatus.OK, result)
            except SignatureVerificationError as exc:
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)})
            except (SecretDecryptionError, ValueError, KeyError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return

        if path == "/v1/rollback":
            result = self.bayd_server.reconciler.rollback()
            status = HTTPStatus.OK if result.get("ok") else HTTPStatus.CONFLICT
            self._send_json(status, result)
            return

        if path == "/v1/adopt":
            try:
                manifest, _ = self._parse_manifest_from_body(body)
                result = self.bayd_server.reconciler.adopt_v2(manifest)
                self._send_json(HTTPStatus.OK, result)
            except SignatureVerificationError as exc:
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)})
            except (SecretDecryptionError, ValueError, KeyError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return

        if path == "/v1/webhook/pull-image":
            try:
                result = self.bayd_server.builder.handle_pull_image(body)
                status = HTTPStatus.OK if result.get("ok") else HTTPStatus.CONFLICT
                self._send_json(status, result)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"unknown route {path!r}"})

    def _handle_apply_streaming(
        self,
        manifest: HostManifest,
        *,
        remove_orphans: bool,
    ) -> None:
        # Pre-verify signature before opening streaming headers so tampered manifests get 403
        try:
            self.bayd_server.reconciler._verify_signature(manifest)
        except SignatureVerificationError as exc:
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)})
            return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Connection", "close")
        self.end_headers()

        def _write_line(obj: Mapping[str, Any]) -> None:
            line = (json.dumps(obj, sort_keys=True) + "\n").encode("utf-8")
            self.wfile.write(line)
            self.wfile.flush()

        try:
            result = self.bayd_server.reconciler.apply(
                manifest,
                stream_cb=_write_line,
                remove_orphans=remove_orphans,
            )
            promoted = self.bayd_server.builder.reconcile_held_builds(manifest)
            if promoted:
                result["promoted_held_builds"] = promoted
            _write_line({"event": "result", "data": result})
        except Exception as exc:  # noqa: BLE001
            _write_line({"event": "error", "error": f"{type(exc).__name__}: {exc}"})


def create_server(
    config: BaydConfig,
    *,
    docker_client: DockerClient,
    state: StateStore | None = None,
    telemetry: TelemetryRegistry | None = None,
    host_hooks: HostHooks | None = None,
    build_runner: BuildRunner | None = None,
) -> BaydHTTPServer:
    """Wire together state, telemetry, reconciler, builder, and ``BaydHTTPServer``."""
    state_store = state or StateStore(config.state_dir)
    reg = telemetry or TelemetryRegistry()
    reconciler = HostReconciler(
        config=config,
        docker_client=docker_client,
        state=state_store,
        telemetry=reg,
        host_hooks=host_hooks,
    )
    builder = HostBuilder(
        config=config,
        reconciler=reconciler,
        state=state_store,
        telemetry=reg,
        build_runner=build_runner,
    )
    return BaydHTTPServer(
        (config.listen_host, config.listen_port),
        config=config,
        reconciler=reconciler,
        builder=builder,
        telemetry=reg,
    )
