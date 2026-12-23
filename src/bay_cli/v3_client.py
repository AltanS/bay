"""Bay v3 direct control-plane transport client (HTTP/Tailnet + multiplexed SSH fallback).

Talks directly to ``bayd`` over HTTP/HTTPS (typically across the Tailnet) using
only the Python standard library (``urllib.request`` / ``http.client``) so CLI
startup stays fast and never imports ``requests`` or ``ruamel.yaml``.

For hosts where ``bayd`` is not yet running, :class:`SshBridgeClient` provides a
zero-daemon fallback using multiplexed SSH (``ControlMaster=auto``) that pipes a
signed desired-state bundle straight into ``python3 -m bay_reconcile``, bypassing
Ansible completely.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import re
import shlex
import ssl
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bay_cli.errors import BayError, ErrorCode
from bay_spec.models import HostManifest, container_spec_to_dict

StreamCallback = Callable[[dict[str, Any]], None]
SubprocessRunner = Callable[..., subprocess.CompletedProcess[str]]

DEFAULT_BAYD_PORT = 9443
DEFAULT_TIMEOUT = 30.0
DEFAULT_APPLY_TIMEOUT = 180.0


class BaydClientError(BayError):
    """Structured transport or API error returned by ``bayd`` or SSH bridge.

    ``connect_failed`` means that no connection was made, so the box did not get
    the request. It is the only state in which a mutating call may be sent again.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        endpoint: str = "",
        box_name: str = "",
        payload: dict[str, Any] | None = None,
        hint: str | None = None,
        timed_out: bool = False,
        connect_failed: bool = False,
    ) -> None:
        super().__init__(message, code=ErrorCode.REMOTE_ERROR, hint=hint)
        self.status_code = status_code
        self.endpoint = endpoint
        self.box_name = box_name
        self.payload = payload
        self.timed_out = timed_out
        self.connect_failed = connect_failed

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            **super().to_dict(),
            "status_code": self.status_code,
            "endpoint": self.endpoint,
            "box_name": self.box_name,
        }
        if self.payload is not None:
            out["payload"] = self.payload
        return out


def parse_prometheus_metrics(text: str) -> dict[str, float]:
    """Parse Prometheus exposition text into a mapping of metric key -> float value."""
    parsed: dict[str, float] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        key = parts[0]
        try:
            parsed[key] = float(parts[1])
        except ValueError:
            continue
    return parsed


def _manifest_dict(manifest: HostManifest | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(manifest, HostManifest):
        return manifest.to_dict()
    return dict(manifest)


def _normalize_base_url(base_url: str) -> str:
    url = base_url.strip().rstrip("/")
    if not url:
        raise ValueError("base_url must be non-empty")
    if "://" not in url:
        url = f"http://{url}"
    return url


class ConnectPhaseError(OSError):
    """The TCP connect failed (refused, unresolved, unreachable or timed out).

    ``urllib`` wraps a failed connect and a failed send in the same ``URLError``,
    so the connection classes below mark the first one. ``__cause__`` is the
    original error.
    """


class _MarkConnectErrors:
    """Mixin for ``http.client`` connections: a failed ``connect`` is marked."""

    def connect(self) -> None:
        try:
            super().connect()  # type: ignore[misc]
        except ssl.SSLError:
            # The host did answer. A bad certificate is no reason to take another way in.
            raise
        except OSError as exc:
            raise ConnectPhaseError(str(exc)) from exc


class _HTTPConnection(_MarkConnectErrors, http.client.HTTPConnection):
    pass


class _HTTPSConnection(_MarkConnectErrors, http.client.HTTPSConnection):
    pass


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(_HTTPConnection, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, context: ssl.SSLContext | None) -> None:
        super().__init__(context=context)
        self._bay_context = context

    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(_HTTPSConnection, req, context=self._bay_context)


def open_bayd_url(
    req: urllib.request.Request,
    *,
    timeout: float,
    ssl_context: ssl.SSLContext | None = None,
) -> Any:
    """``urllib.request.urlopen``, but :func:`is_connect_failure` can read its errors."""
    opener = urllib.request.build_opener(_HTTPHandler(), _HTTPSHandler(ssl_context))
    return opener.open(req, timeout=timeout)


def is_connect_failure(exc: BaseException) -> bool:
    """True only when the request of :func:`open_bayd_url` never left this machine."""
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    return isinstance(reason, ConnectPhaseError)


#: Calls that change the box. When their answer is lost, the result is unknown.
_MUTATING_PATHS = ("/v1/apply", "/v1/rollback")


def _unknown_result_note(path: str) -> str:
    """What to do after a mutating call lost its answer. Empty for a read-only call."""
    if path not in _MUTATING_PATHS:
        return ""
    note = (
        "; the result is unknown and the box may still be working. "
        "Check it with `bay v3 status` first"
    )
    if path == "/v1/rollback":
        return f"{note}. Do not repeat the rollback: a second one goes back to the bad manifest"
    return note


class BaydClient:
    """Direct HTTP/Tailnet client for a single ``bayd`` host daemon."""

    def __init__(
        self,
        base_url: str,
        *,
        box_name: str = "",
        bearer_token: str | None = None,
        tailnet_device: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        apply_timeout: float | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self.base_url = _normalize_base_url(base_url)
        self.box_name = box_name
        self.bearer_token = bearer_token
        self.tailnet_device = tailnet_device
        self.timeout = timeout
        self.apply_timeout = (
            apply_timeout if apply_timeout is not None else max(timeout, DEFAULT_APPLY_TIMEOUT)
        )
        self.ssl_context = ssl_context

    def _headers(self, *, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": "bay-cli/3.0.0",
        }
        if self.bearer_token:
            headers["Authorization"] = f"Bearer {self.bearer_token}"
        if self.tailnet_device:
            headers["X-Tailnet-Device"] = self.tailnet_device
        if extra:
            headers.update(extra)
        return headers

    def _open(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        extra_headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> Any:
        url = f"{self.base_url}{path}"
        headers = self._headers(extra=extra_headers)
        if body is not None:
            headers.setdefault("Content-Type", "application/json; charset=utf-8")
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        effective_timeout = self.timeout if timeout is None else timeout
        try:
            return open_bayd_url(
                req, timeout=effective_timeout, ssl_context=self.ssl_context
            )
        except urllib.error.HTTPError as exc:
            raw_err = exc.read()
            payload: dict[str, Any] | None = None
            detail = f"HTTP {exc.code}"
            try:
                parsed = json.loads(raw_err.decode("utf-8"))
                if isinstance(parsed, dict):
                    payload = parsed
                    if parsed.get("error"):
                        detail = str(parsed["error"])
            except (UnicodeDecodeError, ValueError):
                text = raw_err.decode("utf-8", errors="replace").strip()
                if text:
                    detail = text
            raise BaydClientError(
                f"bayd {method} {path} failed ({exc.code}): {detail}",
                status_code=exc.code,
                endpoint=path,
                box_name=self.box_name,
                payload=payload,
            ) from exc
        except (OSError, http.client.HTTPException) as exc:
            raise self._transport_error(method, path, exc, timeout=effective_timeout) from exc

    def _transport_error(
        self, method: str, path: str, exc: Exception, *, timeout: float
    ) -> BaydClientError:
        """Say whether the request never reached the box, or only its answer is missing."""
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        connect_failed = is_connect_failure(exc)
        cause = reason.__cause__ if isinstance(reason, ConnectPhaseError) else reason
        timed_out = isinstance(cause, TimeoutError)
        if connect_failed:
            message = f"bayd {method} {path} unreachable at {self.base_url}: {reason}"
            hint = "Check Tailnet connectivity, bayd service health, or fall back to SSH bridge."
        else:
            what = (
                f"timed out after {timeout:g}s at {self.base_url}"
                if timed_out
                else f"got no complete answer from {self.base_url}: {reason}"
            )
            message = f"bayd {method} {path} {what}{_unknown_result_note(path)}"
            hint = "Inspect live box state via `bay v3 status` before retrying."
        return BaydClientError(
            message,
            status_code=None,
            endpoint=path,
            box_name=self.box_name,
            hint=hint,
            timed_out=timed_out,
            connect_failed=connect_failed,
        )

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        extra_headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        encoded = (
            json.dumps(json_body, sort_keys=True).encode("utf-8")
            if json_body is not None
            else None
        )
        try:
            with self._open(
                method,
                path,
                body=encoded,
                extra_headers=extra_headers,
                timeout=timeout,
            ) as resp:
                raw = resp.read()
        except (OSError, http.client.HTTPException) as exc:
            raise self._transport_error(
                method, path, exc, timeout=self.timeout if timeout is None else timeout
            ) from exc
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise BaydClientError(
                f"bayd {method} {path} returned invalid JSON",
                status_code=None,
                endpoint=path,
                box_name=self.box_name,
            ) from exc
        if not isinstance(parsed, dict):
            raise BaydClientError(
                f"bayd {method} {path} returned non-object JSON",
                status_code=None,
                endpoint=path,
                box_name=self.box_name,
            )
        return parsed

    def health(self) -> dict[str, Any]:
        """Call ``GET /v1/health``."""
        return self._request_json("GET", "/v1/health")

    def status(self, *, env: str | None = None) -> dict[str, Any]:
        """Call ``GET /v1/status``."""
        path = "/v1/status"
        if env:
            path = f"{path}?{urllib.parse.urlencode({'env': env})}"
        return self._request_json("GET", path)

    def plan(
        self,
        manifest: HostManifest | Mapping[str, Any],
        *,
        remove_orphans: bool = False,
    ) -> dict[str, Any]:
        """Call ``POST /v1/plan`` with a signed or unsigned ``HostManifest``."""
        payload = {
            "manifest": _manifest_dict(manifest),
            "remove_orphans": remove_orphans,
        }
        return self._request_json("POST", "/v1/plan", json_body=payload)

    def apply(
        self,
        manifest: HostManifest | Mapping[str, Any],
        *,
        remove_orphans: bool = False,
        stream_cb: StreamCallback | None = None,
    ) -> dict[str, Any]:
        """Call ``POST /v1/apply``, streaming NDJSON progress when ``stream_cb`` is given."""
        payload = {
            "manifest": _manifest_dict(manifest),
            "remove_orphans": remove_orphans,
        }
        if stream_cb is None:
            return self._request_json(
                "POST", "/v1/apply", json_body=payload, timeout=self.apply_timeout
            )

        encoded = json.dumps(payload, sort_keys=True).encode("utf-8")
        final_result: dict[str, Any] | None = None
        with self._open(
            "POST",
            "/v1/apply",
            body=encoded,
            extra_headers={"Accept": "application/x-ndjson"},
            timeout=self.apply_timeout,
        ) as resp:
            while True:
                # Only the read is guarded: an error of ``stream_cb`` is the caller's own.
                try:
                    raw_line = resp.readline()
                except (OSError, http.client.HTTPException) as exc:
                    raise self._transport_error(
                        "POST", "/v1/apply", exc, timeout=self.apply_timeout
                    ) from exc
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError as exc:
                    raise BaydClientError(
                        f"bayd streaming /v1/apply returned invalid NDJSON: {line[:120]}",
                        endpoint="/v1/apply",
                        box_name=self.box_name,
                    ) from exc
                if not isinstance(event, dict):
                    continue
                stream_cb(event)
                ev_type = event.get("event")
                if ev_type == "error":
                    raise BaydClientError(
                        f"bayd streaming apply error: {event.get('error', 'unknown error')}",
                        endpoint="/v1/apply",
                        box_name=self.box_name,
                        payload=event,
                    )
                if ev_type == "result" and isinstance(event.get("data"), dict):
                    final_result = dict(event["data"])

        if final_result is None:
            raise BaydClientError(
                "bayd streaming /v1/apply closed without a final result event"
                f"{_unknown_result_note('/v1/apply')}",
                endpoint="/v1/apply",
                box_name=self.box_name,
            )
        return final_result

    def rollback(self) -> dict[str, Any]:
        """Call ``POST /v1/rollback``. It is an apply on the box, so it gets the apply limit.

        Never retried here: a second rollback goes back to the manifest that the
        first one replaced.
        """
        return self._request_json(
            "POST", "/v1/rollback", json_body={}, timeout=self.apply_timeout
        )

    def adopt(self, manifest: HostManifest | Mapping[str, Any]) -> dict[str, Any]:
        """Call ``POST /v1/adopt`` to verify zero-restart v2 -> v3 adoption."""
        return self._request_json(
            "POST",
            "/v1/adopt",
            json_body={"manifest": _manifest_dict(manifest)},
        )

    def list_forensics(self) -> dict[str, Any]:
        """Call ``GET /v1/forensics``."""
        return self._request_json("GET", "/v1/forensics")

    def get_forensic(self, bundle_id: str) -> dict[str, Any]:
        """Call ``GET /v1/forensics/<bundle_id>``."""
        safe_id = urllib.parse.quote(bundle_id, safe="")
        return self._request_json("GET", f"/v1/forensics/{safe_id}")

    def logs(
        self,
        service: str,
        *,
        tail: int = 200,
        scrub: bool = True,
    ) -> dict[str, Any]:
        """Call ``GET /v1/logs/<service>?tail=<n>&scrub=<0|1>``."""
        safe_service = urllib.parse.quote(service, safe="")
        query = urllib.parse.urlencode({"tail": max(1, tail), "scrub": "1" if scrub else "0"})
        return self._request_json("GET", f"/v1/logs/{safe_service}?{query}")

    def metrics(self) -> str:
        """Call ``GET /metrics`` and return raw Prometheus exposition text."""
        with self._open("GET", "/metrics", extra_headers={"Accept": "text/plain"}) as resp:
            data: bytes = resp.read()
        return data.decode("utf-8", errors="replace")


def _replica_base(name: str, names: set[str]) -> str | None:
    """``web`` for the replica ``web-2``, or None when ``name`` is a service of its own.

    ``bayd`` uses the same rule. It is a replica only when no container has the
    base name and ``<base>-1`` is in the same manifest. A service called
    ``api-2`` next to ``api`` must not get the env of ``api``.
    """
    base, sep, suffix = name.rpartition("-")
    if sep and suffix.isdigit() and base not in names and f"{base}-1" in names:
        return base
    return None


def manifest_to_reconcile_bundle(
    manifest: HostManifest,
    *,
    remove_orphans: bool = False,
    resolved_envs: Mapping[str, Mapping[str, str]] | None = None,
) -> dict[str, Any]:
    """Convert a ``HostManifest`` into a ``bay_reconcile`` JSON bundle for SSH fallback.

    Preserves ``manifest_id``, ``signature``, and ``signer_key_id`` metadata in
    the bundle envelope while producing a container array directly consumable by
    ``bay_reconcile.bundle.load_bundle``.
    """
    env_lookup: dict[str, dict[str, str]] = {}
    for ef in manifest.env_files:
        if ef.plaintext:
            env_lookup[ef.service] = dict(ef.plaintext)
    if resolved_envs:
        for svc, vals in resolved_envs.items():
            env_lookup[svc] = dict(vals)

    names = {spec.name for spec in manifest.containers}
    bundle_containers: list[dict[str, Any]] = []
    for spec in manifest.containers:
        raw = container_spec_to_dict(spec)
        # bay_reconcile.bundle expects `cpus` (float) instead of `nano_cpus`
        nano_cpus = raw.pop("nano_cpus", None)
        if isinstance(nano_cpus, int) and nano_cpus > 0:
            raw["cpus"] = round(nano_cpus / 1e9, 6)
        # bay_reconcile.bundle expects `shm_size` as a size string (e.g. "256m" or "1024b")
        shm_size = raw.get("shm_size")
        if isinstance(shm_size, int) and shm_size > 0:
            raw["shm_size"] = f"{shm_size}b"
        # Merge resolved plaintext env when container spec env is empty
        if not raw.get("env"):
            merged = env_lookup.get(spec.name)
            if merged is None:
                base = _replica_base(spec.name, names)
                if base is not None:
                    merged = env_lookup.get(base)
            if merged:
                raw["env"] = dict(merged)
        bundle_containers.append(raw)

    return {
        "stack": manifest.fleet_name or "bay",
        "managed_label": "bay.managed",
        "remove_orphans": remove_orphans,
        "containers": bundle_containers,
        "manifest_id": manifest.manifest_id,
        "fleet_commit": manifest.fleet_commit,
        "box_name": manifest.box_name,
        "env": manifest.env,
        "signature": manifest.signature,
        "signer_key_id": manifest.signer_key_id,
    }


#: ``bay_reconcile.planner.describe`` action word -> the action kind of a bayd plan.
_KIND_BY_ACTION_WORD = {
    "noop": "NoOp",
    "create": "Create",
    "recreate": "Recreate",
    "remove": "Remove",
}


def _plan_actions(containers: object, manifest: HostManifest) -> list[dict[str, str]] | None:
    """``[{kind, name}]`` as bayd reports it, or None when the box sent another shape.

    ``describe`` calls a canary swap a ``recreate`` and marks it with the
    ``zero_downtime`` reason.
    """
    if not isinstance(containers, list):
        return None
    actions: list[dict[str, str]] = []
    for entry in containers:
        if not isinstance(entry, Mapping):
            return None
        name = entry.get("name")
        kind = _KIND_BY_ACTION_WORD.get(str(entry.get("action")))
        if not isinstance(name, str) or not name or kind is None:
            return None
        reasons = entry.get("reasons")
        if kind == "Recreate" and isinstance(reasons, list):
            if any(str(r).startswith("zero_downtime:") for r in reasons):
                kind = "CanarySwap"
        actions.append({"kind": kind, "name": name})
    # The planner gives one action for each container of the manifest.
    if {spec.name for spec in manifest.containers} - {a["name"] for a in actions}:
        return None
    return actions


_REMOTE_RECONCILE_SHIM = (
    "import os, subprocess, sys, tempfile; "
    "data = sys.stdin.buffer.read(); "
    "fd, path = tempfile.mkstemp(prefix='bay-v3-bundle-', suffix='.json'); "
    "os.chmod(path, 0o600); "
    "os.write(fd, data); os.close(fd); "
    "args = [sys.executable, '-m', 'bay_reconcile', path] + sys.argv[1:]; "
    "rc = 1\n"
    "try:\n"
    "    proc = subprocess.run(args, check=False)\n"
    "    rc = proc.returncode\n"
    "finally:\n"
    "    try: os.unlink(path)\n"
    "    except OSError: pass\n"
    "raise SystemExit(rc)"
)

# Constant source: the env name arrives as ``sys.argv[1]`` and is never part of
# the code. Keep it that way, this runs on the box as root.
_REMOTE_RECEIPT_SHIM = (
    "import json, pathlib, sys; "
    "p = pathlib.Path('/var/lib/bay/receipts') / (sys.argv[1] + '.json'); "
    "print(p.read_text() if p.is_file() else json.dumps({'ok': True, 'receipt': None}))"
)

# Neither pattern lets a value start with "-", so ssh cannot read it as an option.
_SAFE_SSH_USER_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,63}")
# Hostname, ssh_config alias, IPv4, or IPv6 (optionally bracketed / with a zone).
_SAFE_SSH_HOST_RE = re.compile(r"[A-Za-z0-9_:\[][A-Za-z0-9._:%\[\]-]{0,254}")


def _validate_ssh_target(user: str, host: str) -> None:
    """Refuse an SSH user or host that could change what ``ssh`` runs (fail-closed)."""
    if not isinstance(user, str) or not _SAFE_SSH_USER_RE.fullmatch(user):
        raise BayError(
            f"invalid ssh_user {user!r}",
            code=ErrorCode.VALIDATION_ERROR,
            field="ssh_user",
            hint="Use a plain Unix account name: letters, digits, '.', '_' or '-', "
            "and no leading '-'.",
        )
    if not isinstance(host, str) or not _SAFE_SSH_HOST_RE.fullmatch(host):
        raise BayError(
            f"invalid SSH host {host!r}",
            code=ErrorCode.VALIDATION_ERROR,
            field="ssh_host",
            hint="Use a hostname, an ssh_config alias or an IP address.",
        )


@dataclass
class SshBridgeClient:
    """Zero-daemon multiplexed SSH transport piping bundles straight to ``bay_reconcile``."""

    host: str
    box_name: str = ""
    user: str = "root"
    port: int = 22
    identity_file: str | None = None
    control_path: str | None = None
    control_persist: int = 60
    python_bin: str = "python3"
    timeout: float = 120.0
    runner: SubprocessRunner | None = None

    def __post_init__(self) -> None:
        _validate_ssh_target(self.user, self.host)

    def _resolved_control_path(self) -> str:
        if self.control_path:
            return self.control_path
        digest = hashlib.sha256(f"{self.user}@{self.host}:{self.port}".encode()).hexdigest()[:16]
        return str(Path(tempfile.gettempdir()) / f"bay-v3-cm-{digest}.sock")

    def build_ssh_argv(self, remote_cmd: str) -> list[str]:
        """Build a multiplexed ``ssh -o ControlMaster=auto`` command argv."""
        # Checked again here because the dataclass fields are mutable.
        _validate_ssh_target(self.user, self.host)
        argv = [
            "ssh",
            "-o",
            "ControlMaster=auto",
            "-o",
            f"ControlPersist={max(1, self.control_persist)}",
            "-o",
            f"ControlPath={self._resolved_control_path()}",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-p",
            str(self.port),
        ]
        if self.identity_file:
            argv.extend(["-i", self.identity_file])
        # "--" ends option parsing, so the destination is never read as an option.
        argv.extend(["--", f"{self.user}@{self.host}", remote_cmd])
        return argv

    def _run(self, remote_cmd: str, *, stdin_data: str = "") -> subprocess.CompletedProcess[str]:
        argv = self.build_ssh_argv(remote_cmd)
        exec_fn: SubprocessRunner = self.runner or subprocess.run
        try:
            return exec_fn(
                argv,
                input=stdin_data,
                text=True,
                capture_output=True,
                timeout=self.timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise BaydClientError(
                f"SSH bridge to {self.user}@{self.host}:{self.port} failed: {exc}",
                endpoint="ssh://bay_reconcile",
                box_name=self.box_name or self.host,
            ) from exc

    def _refuse_sealed_env_files(
        self,
        manifest: HostManifest,
        resolved_envs: Mapping[str, Mapping[str, str]] | None,
    ) -> None:
        """Stop before SSH when a service would start without its secrets.

        Only ``bayd`` has the key that opens a sealed env file. Without the
        values the container starts with no secrets but keeps the intended
        config hash, so the next plan calls it ``NoOp``.
        """
        known = resolved_envs or {}
        missing = sorted(
            {
                ef.service
                for ef in manifest.env_files
                if ef.encrypted_box_payload and not known.get(ef.service)
            }
        )
        if missing:
            box = self.box_name or self.host
            raise BaydClientError(
                f"refusing the SSH bridge to {box}: the secrets of {', '.join(missing)} are "
                "sealed for bayd, and SSH would start the containers without them. "
                "Make bayd reachable and try again",
                endpoint="ssh://bay_reconcile",
                box_name=box,
                hint="Check the tailnet or the tunnel to the box, and bayd.service on it.",
            )

    def _run_reconcile(
        self,
        manifest: HostManifest,
        *,
        plan_only: bool,
        remove_orphans: bool = False,
        resolved_envs: Mapping[str, Mapping[str, str]] | None = None,
    ) -> dict[str, Any]:
        bundle = manifest_to_reconcile_bundle(
            manifest,
            remove_orphans=remove_orphans,
            resolved_envs=resolved_envs,
        )
        extra_arg = " --plan-only" if plan_only else ""
        remote_cmd = (
            f"{shlex.quote(self.python_bin)} -c "
            f"{shlex.quote(_REMOTE_RECONCILE_SHIM)}{extra_arg}"
        )
        proc = self._run(remote_cmd, stdin_data=json.dumps(bundle, sort_keys=True))
        stdout = (proc.stdout or "").strip()
        if not stdout:
            stderr_msg = (proc.stderr or "").strip()
            raise BaydClientError(
                f"SSH bridge returned empty output (rc={proc.returncode}): {stderr_msg}",
                endpoint="ssh://bay_reconcile",
                box_name=self.box_name or self.host,
            )
        try:
            parsed = json.loads(stdout.splitlines()[-1])
        except ValueError as exc:
            raise BaydClientError(
                f"SSH bridge returned invalid JSON (rc={proc.returncode}): {stdout[:160]}",
                endpoint="ssh://bay_reconcile",
                box_name=self.box_name or self.host,
            ) from exc
        if not isinstance(parsed, dict):
            raise BaydClientError(
                "SSH bridge returned non-object JSON",
                endpoint="ssh://bay_reconcile",
                box_name=self.box_name or self.host,
            )
        if proc.returncode != 0 and parsed.get("ok") is not False:
            parsed["ok"] = False
            fallback_err = (proc.stderr or "").strip() or f"exit code {proc.returncode}"
            parsed.setdefault("error", fallback_err)
        parsed["transport"] = "ssh-bridge"
        parsed.setdefault("manifest_id", manifest.manifest_id)
        parsed.setdefault("fleet_commit", manifest.fleet_commit)
        parsed.setdefault("box", manifest.box_name or self.box_name or self.host)
        parsed.setdefault("env", manifest.env)
        return parsed

    def health(self) -> dict[str, Any]:
        """Verify SSH reachability over the multiplexed ControlMaster socket."""
        proc = self._run("echo bay-ssh-ok")
        ok = proc.returncode == 0 and "bay-ssh-ok" in (proc.stdout or "")
        if not ok:
            raise BaydClientError(
                f"SSH health probe failed (rc={proc.returncode}): {(proc.stderr or '').strip()}",
                endpoint="ssh://health",
                box_name=self.box_name or self.host,
            )
        return {
            "ok": True,
            "status": "healthy",
            "transport": "ssh-bridge",
            "box": self.box_name or self.host,
        }

    def status(self, *, env: str | None = None) -> dict[str, Any]:
        """Read the latest v2/v3 deploy receipt over SSH."""
        target_env = env or "prod"
        # The env names one file in the receipts directory. A separator would
        # leave that directory, and NUL cannot travel in an argv.
        if "/" in target_env or "\0" in target_env:
            raise BayError(
                f"invalid env {target_env!r}",
                code=ErrorCode.VALIDATION_ERROR,
                field="env",
                hint="Use the environment name, for example 'prod'.",
            )
        proc = self._run(
            f"{shlex.quote(self.python_bin)} -c {shlex.quote(_REMOTE_RECEIPT_SHIM)} "
            f"{shlex.quote(target_env)}"
        )
        receipt: dict[str, Any] | None = None
        if proc.returncode == 0 and (proc.stdout or "").strip():
            try:
                loaded = json.loads(proc.stdout)
                if isinstance(loaded, dict) and "receipt" not in loaded:
                    receipt = loaded
                elif isinstance(loaded, dict):
                    val = loaded.get("receipt")
                    receipt = val if isinstance(val, dict) else None
            except ValueError:
                receipt = None
        return {
            "ok": proc.returncode == 0,
            "transport": "ssh-bridge",
            "bayd_version": None,
            "box": self.box_name or self.host,
            "env": target_env,
            "receipt": receipt,
            "containers": {},
        }

    def plan(
        self,
        manifest: HostManifest,
        *,
        remove_orphans: bool = False,
        resolved_envs: Mapping[str, Mapping[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Run ``python3 -m bay_reconcile --plan-only`` over multiplexed SSH.

        ``actions``, ``summary`` and ``is_noop`` have the shape of a bayd plan,
        because the policy gate reads both.
        """
        self._refuse_sealed_env_files(manifest, resolved_envs)
        raw = self._run_reconcile(
            manifest,
            plan_only=True,
            remove_orphans=remove_orphans,
            resolved_envs=resolved_envs,
        )
        if raw.get("ok") is False:
            return {**raw, "actions": [], "summary": {}, "is_noop": False}
        actions = _plan_actions(raw.get("containers"), manifest)
        if actions is None:
            raise BaydClientError(
                "SSH bridge returned a plan that this CLI cannot read "
                "(no action for each container)",
                endpoint="ssh://bay_reconcile",
                box_name=self.box_name or self.host,
                hint="Update Bay on the box, or make bayd reachable.",
            )
        return {
            **raw,
            "actions": actions,
            "summary": dict(Counter(a["kind"] for a in actions)),
            "is_noop": all(a["kind"] == "NoOp" for a in actions),
        }

    def apply(
        self,
        manifest: HostManifest,
        *,
        remove_orphans: bool = False,
        stream_cb: StreamCallback | None = None,
        resolved_envs: Mapping[str, Mapping[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Run ``python3 -m bay_reconcile`` over multiplexed SSH."""
        self._refuse_sealed_env_files(manifest, resolved_envs)
        if stream_cb is not None:
            stream_cb(
                {
                    "event": "ssh_bridge_start",
                    "box": self.box_name or self.host,
                    "manifest_id": manifest.manifest_id,
                }
            )
        raw = self._run_reconcile(
            manifest,
            plan_only=False,
            remove_orphans=remove_orphans,
            resolved_envs=resolved_envs,
        )
        if stream_cb is not None:
            stream_cb(
                {
                    "event": "complete",
                    "box": self.box_name or self.host,
                    "ok": bool(raw.get("ok", False)),
                    "changed": bool(raw.get("changed", False)),
                }
            )
        return raw


class AutoFallbackClient:
    """Prefers direct ``bayd`` HTTP/Tailnet and falls back to multiplexed SSH on connect error."""

    def __init__(
        self,
        bayd_client: BaydClient,
        ssh_fallback: SshBridgeClient | None = None,
    ) -> None:
        self.bayd = bayd_client
        self.ssh = ssh_fallback

    def health(self) -> dict[str, Any]:
        try:
            return self.bayd.health()
        except BaydClientError as exc:
            if exc.status_code is None and self.ssh is not None:
                return self.ssh.health()
            raise

    def status(self, *, env: str | None = None) -> dict[str, Any]:
        try:
            return self.bayd.status(env=env)
        except BaydClientError as exc:
            if exc.status_code is None and self.ssh is not None:
                # The receipt is still useful, but the operator must see that the
                # daemon is down. ``ok`` stays as it is, scripts read it.
                return {
                    **self.ssh.status(env=env),
                    "transport": "ssh",
                    "bayd_reachable": False,
                    "bayd_error": str(exc),
                }
            raise

    def plan(
        self,
        manifest: HostManifest,
        *,
        remove_orphans: bool = False,
    ) -> dict[str, Any]:
        try:
            return self.bayd.plan(manifest, remove_orphans=remove_orphans)
        except BaydClientError as exc:
            if exc.status_code is None and self.ssh is not None:
                return self.ssh.plan(manifest, remove_orphans=remove_orphans)
            raise

    def apply(
        self,
        manifest: HostManifest,
        *,
        remove_orphans: bool = False,
        stream_cb: StreamCallback | None = None,
    ) -> dict[str, Any]:
        try:
            return self.bayd.apply(
                manifest,
                remove_orphans=remove_orphans,
                stream_cb=stream_cb,
            )
        except BaydClientError as exc:
            # Only when no connection was made. After a timeout or a dropped
            # connection bayd may have applied the manifest already, or still be
            # at it, and a second apply over SSH would run next to it.
            if exc.connect_failed and self.ssh is not None:
                return self.ssh.apply(
                    manifest,
                    remove_orphans=remove_orphans,
                    stream_cb=stream_cb,
                )
            raise

    def rollback(self) -> dict[str, Any]:
        return self.bayd.rollback()

    def adopt(self, manifest: HostManifest) -> dict[str, Any]:
        return self.bayd.adopt(manifest)

    def list_forensics(self) -> dict[str, Any]:
        return self.bayd.list_forensics()

    def get_forensic(self, bundle_id: str) -> dict[str, Any]:
        return self.bayd.get_forensic(bundle_id)

    def logs(self, service: str, *, tail: int = 200, scrub: bool = True) -> dict[str, Any]:
        return self.bayd.logs(service, tail=tail, scrub=scrub)

    def metrics(self) -> str:
        return self.bayd.metrics()
