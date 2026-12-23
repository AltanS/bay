"""HTTP API server for ``bayd`` (ThreadingHTTPServer + auth + NDJSON streaming)."""
from __future__ import annotations

import hmac
import json
import re
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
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
from .reconciler import (
    BAYD_VERSION,
    HostHooks,
    HostReconciler,
    ManifestRefusedError,
    SignatureVerificationError,
)
from .state import HostShuttingDown, StateStore
from .telemetry import TelemetryRegistry

_MAX_BODY_BYTES = 16 * 1024 * 1024  # 16 MiB
_SAFE_SERVICE_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
#: Routes that can change this host. A stop refuses them and waits for the running ones.
_CHANGE_ROUTES = frozenset(
    {"/v1/apply", "/v1/rollback", "/v1/webhook/github", "/v1/webhook/pull-image"}
)

#: An HTTP status and the JSON object that goes with it.
Answer = tuple[int, dict[str, Any]]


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
        self._draining = threading.Event()
        self._running_changes = 0
        self._changes = threading.Condition()
        super().__init__(server_address, BaydRequestHandler)

    @contextmanager
    def change_request(self) -> Iterator[None]:
        """Count one request that can change the host, until its answer is sent."""
        with self._changes:
            if self._draining.is_set():
                raise HostShuttingDown
            self._running_changes += 1
        try:
            yield
        finally:
            with self._changes:
                self._running_changes -= 1
                self._changes.notify_all()

    def begin_drain(self) -> None:
        """Refuse new changes with 503. The change that runs now goes on."""
        self._draining.set()
        self.reconciler.state.begin_shutdown()

    def drain(self, timeout: float) -> bool:
        """Wait for the running change and its answer. False when ``timeout`` passes.

        The handler threads are daemon threads, so without this wait an apply dies with
        the process: containers changed, but no receipt and no state.
        """
        self.begin_drain()
        deadline = time.monotonic() + timeout
        with self._changes:
            if not self._changes.wait_for(lambda: self._running_changes == 0, timeout):
                return False
        return self.reconciler.state.wait_until_idle(deadline - time.monotonic())


class BaydRequestHandler(BaseHTTPRequestHandler):
    """HTTP request dispatcher with fail-closed auth and NDJSON streaming."""

    protocol_version = "HTTP/1.1"
    _body_read = False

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
        self._body_read = True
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
            # As bytes: compare_digest raises on a str that is not ASCII.
            if cfg.bearer_token and hmac.compare_digest(
                provided.encode("utf-8", "surrogateescape"), cfg.bearer_token.encode("utf-8")
            ):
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
            # Scrubbed unless the caller asks for the raw text with scrub=0.
            scrub_param = (query.get("scrub") or ["1"])[0].lower()
            scrub = scrub_param not in ("0", "false", "no")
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
            rendered = raw_logs
            if scrub:
                rendered = scrub_logs(
                    raw_logs,
                    extra_secrets=self.bayd_server.reconciler.known_secret_values(
                        container=service
                    ),
                )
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
        if path != "/v1/webhook/github" and not self._require_auth():
            return
        if path not in _CHANGE_ROUTES:
            self._post(path)
            return
        try:
            with self.bayd_server.change_request():
                self._post(path)
        except HostShuttingDown as exc:
            if not self._body_read:
                # An unread body resets the connection, and the client never sees the 503.
                try:
                    self._read_body()
                except ValueError:
                    pass
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": str(exc)}
            )

    def _post(self, path: str) -> None:
        if path == "/v1/webhook/github":
            self._answer(self._github_webhook)
            return

        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return

        if path == "/v1/apply" and "application/x-ndjson" in (
            self.headers.get("Accept") or ""
        ).lower():
            self._apply_streaming(body)
            return

        routes: dict[str, Callable[[Mapping[str, Any]], Answer]] = {
            "/v1/plan": self._plan,
            "/v1/apply": self._apply,
            "/v1/rollback": self._rollback,
            "/v1/adopt": self._adopt,
            "/v1/webhook/pull-image": self._pull_image,
        }
        route = routes.get(path)
        if route is None:
            self._send_json(
                HTTPStatus.NOT_FOUND, {"ok": False, "error": f"unknown route {path!r}"}
            )
            return
        self._answer(lambda: route(body))

    def _answer(self, action: Callable[[], Answer]) -> None:
        """Send what ``action`` returns, or the error it raises. Always one JSON answer.

        A handler that dies closes the connection, and a client reads that as "bayd is not
        reachable". It can then apply the same manifest again over SSH.
        """
        try:
            status, payload = action()
        except HostShuttingDown:
            raise  # do_POST answers 503
        except Exception as exc:  # noqa: BLE001 - every error gets an answer
            status, payload = self._error_answer(exc)
        self._send_json(status, payload)

    def _error_answer(self, exc: Exception) -> Answer:
        if isinstance(exc, SignatureVerificationError | WebhookAuthError):
            return HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)}
        if isinstance(exc, ManifestRefusedError):
            return HTTPStatus.CONFLICT, {"ok": False, "error": str(exc), **exc.details}
        if isinstance(exc, SecretDecryptionError | ValueError | KeyError):
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)}
        return HTTPStatus.INTERNAL_SERVER_ERROR, {
            "ok": False,
            "error": self._report_unexpected(exc),
        }

    def _report_unexpected(self, exc: Exception) -> str:
        """Log the traceback on the box, and return one scrubbed line for the client."""
        reconciler = self.bayd_server.reconciler
        secrets = reconciler.known_secret_values()
        trace = "".join(traceback.format_exception(exc))
        print(scrub_logs(trace, extra_secrets=secrets), file=sys.stderr, flush=True)
        return reconciler.error_text(exc, secrets=secrets)

    def _github_webhook(self) -> Answer:
        raw_body = self._read_body()
        headers = {k: v for k, v in self.headers.items()}
        return _ok_or_conflict(
            self.bayd_server.builder.handle_github_webhook(headers, raw_body)
        )

    def _plan(self, body: Mapping[str, Any]) -> Answer:
        manifest, remove_orphans = self._parse_manifest_from_body(body)
        return HTTPStatus.OK, self.bayd_server.reconciler.plan(
            manifest, remove_orphans=remove_orphans
        )

    def _apply(self, body: Mapping[str, Any]) -> Answer:
        manifest, remove_orphans = self._parse_manifest_from_body(body)
        result = self.bayd_server.reconciler.apply(manifest, remove_orphans=remove_orphans)
        self._promote_held_builds(manifest, result)
        return HTTPStatus.OK, result

    def _rollback(self, body: Mapping[str, Any]) -> Answer:
        del body
        return _ok_or_conflict(self.bayd_server.reconciler.rollback())

    def _adopt(self, body: Mapping[str, Any]) -> Answer:
        manifest, _ = self._parse_manifest_from_body(body)
        return HTTPStatus.OK, self.bayd_server.reconciler.adopt_v2(manifest)

    def _pull_image(self, body: Mapping[str, Any]) -> Answer:
        return _ok_or_conflict(self.bayd_server.builder.handle_pull_image(body))

    def _promote_held_builds(self, manifest: HostManifest, result: dict[str, Any]) -> None:
        """Release the builds that waited for this manifest. Only after a good apply.

        The apply is done and recorded, so nothing here may turn it into an error.
        """
        if not result.get("ok"):
            return
        try:
            promoted = self.bayd_server.builder.reconcile_held_builds(manifest)
        except Exception as exc:  # noqa: BLE001 - see above
            result["warnings"] = [
                *result.get("warnings", ()),
                f"held builds were not checked: {self._report_unexpected(exc)}",
            ]
            return
        if promoted:
            result["promoted_held_builds"] = promoted

    def _apply_streaming(self, body: Mapping[str, Any]) -> None:
        # Check before the 200 goes out, so that a refused manifest still gets its status.
        try:
            manifest, remove_orphans = self._parse_manifest_from_body(body)
            self.bayd_server.reconciler.check_manifest(
                manifest, will_apply=True, remove_orphans=remove_orphans
            )
        except Exception as exc:  # noqa: BLE001 - every error gets an answer
            self._send_json(*self._error_answer(exc))
            return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Connection", "close")
        self.end_headers()

        client_gone = False

        def _write_line(obj: Mapping[str, Any]) -> None:
            nonlocal client_gone
            if client_gone:
                return
            line = (json.dumps(obj, sort_keys=True) + "\n").encode("utf-8")
            try:
                self.wfile.write(line)
                self.wfile.flush()
            except OSError:
                # The reader is gone. The apply must still run to its end, or the
                # containers change and no receipt says so.
                client_gone = True

        try:
            result = self.bayd_server.reconciler.apply(
                manifest,
                stream_cb=_write_line,
                remove_orphans=remove_orphans,
            )
            self._promote_held_builds(manifest, result)
            _write_line({"event": "result", "data": result})
        except HostShuttingDown as exc:
            _write_line({"event": "error", "error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            _write_line({"event": "error", "error": self._report_unexpected(exc)})


def _ok_or_conflict(result: dict[str, Any]) -> Answer:
    return (HTTPStatus.OK if result.get("ok") else HTTPStatus.CONFLICT), result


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
