"""HostBuilder: on-host webhook build & swap engine replacing rebuild.sh.

Verifies GitHub HMAC-SHA256 webhook signatures, deduplicates ``X-GitHub-Delivery``
events, resolves the M123/01 held-build race by tracking per-service
``manifest_commit`` vs ``built_commit`` epochs (auto-promoting ``held_build_ready``
builds once the fleet manifest catches up), enforces per-service circuit breakers,
and performs container swaps through ``bay_reconcile.swap`` / ``HostReconciler``.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from bay_reconcile.receipt import receipt_path, stamp_receipt
from bay_reconcile.swap import swap_container
from bay_spec.models import BuildTargetSpec, HostManifest, container_spec_to_dict

from .config import BaydConfig
from .reconciler import HostReconciler
from .state import StateStore, atomic_write_json
from .telemetry import TelemetryRegistry

BuildRunner = Callable[[BuildTargetSpec, str], str]
# (target, commit_sha) -> built image reference (e.g. "registry.example.com/app:abcdef123456")


class WebhookAuthError(PermissionError):
    """Raised when a GitHub webhook signature is missing or invalid."""


def _now_rfc3339() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _get_header(headers: Mapping[str, str], name: str) -> str:
    target = name.lower()
    for k, v in headers.items():
        if k.lower() == target:
            return str(v).strip()
    return ""


def verify_github_signature(body: bytes, signature_header: str, secret: str) -> bool:
    """Verify GitHub ``X-Hub-Signature-256`` header using constant-time HMAC compare."""
    if not secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(
        secret.encode("utf-8"),
        body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def _default_build_runner(target: BuildTargetSpec, commit: str) -> str:
    repo = target.image_repo or target.service
    short_sha = commit[:12] if commit else "latest"
    return f"{repo}:{short_sha}"


class HostBuilder:
    """Handles GitHub push webhooks, prebuilt image pulls, held builds, and circuit breakers."""

    def __init__(
        self,
        config: BaydConfig,
        reconciler: HostReconciler,
        state: StateStore,
        telemetry: TelemetryRegistry,
        *,
        build_runner: BuildRunner | None = None,
    ) -> None:
        self.config = config
        self.reconciler = reconciler
        self.state = state
        self.telemetry = telemetry
        self._build_runner: BuildRunner = build_runner or _default_build_runner

    def _current_manifest(self) -> HostManifest | None:
        raw = self.state.load().current_manifest
        if not raw:
            return None
        return HostManifest.from_dict(raw)

    def _resolve_webhook_secret(self, target: BuildTargetSpec) -> str:
        secrets = self.config.github_webhook_secrets
        if target.webhook_secret_ref and target.webhook_secret_ref in secrets:
            return secrets[target.webhook_secret_ref]
        if target.service in secrets:
            return secrets[target.service]
        return secrets.get("default", "")

    def _match_target(
        self,
        manifest: HostManifest,
        repo: str,
        branch: str,
    ) -> BuildTargetSpec | None:
        norm_repo = repo.strip().lower().removesuffix(".git")
        for target in manifest.build_targets:
            t_repo = target.repo.strip().lower().removesuffix(".git")
            if t_repo == norm_repo and target.branch == branch:
                return target
        return None

    def _is_circuit_open(
        self, service: str, *, now: float | None = None
    ) -> tuple[bool, dict[str, Any]]:
        st = self.state.load()
        entry = st.circuit_breakers.get(service)
        if not entry:
            return False, {}
        failures = int(entry.get("consecutive_failures", 0))
        opened_at = entry.get("opened_at")
        if failures < self.config.circuit_breaker_threshold or opened_at is None:
            return False, entry
        current = now if now is not None else time.time()
        elapsed = current - float(opened_at)
        if elapsed < self.config.circuit_breaker_cooldown_seconds:
            return True, entry
        return False, entry

    def _record_build_failure(self, service: str, error: str, commit: str) -> dict[str, Any]:
        now = time.time()
        with self.state.update() as st:
            prev = st.circuit_breakers.get(service, {})
            failures = int(prev.get("consecutive_failures", 0)) + 1
            opened_at = (
                prev.get("opened_at")
                if prev.get("opened_at") is not None
                else (now if failures >= self.config.circuit_breaker_threshold else None)
            )
            entry: dict[str, Any] = {
                "service": service,
                "consecutive_failures": failures,
                "opened_at": opened_at,
                "last_error": error,
                "last_commit": commit,
                "updated_at": _now_rfc3339(),
            }
            st.circuit_breakers[service] = entry
        self.telemetry.record_build(service, "failed")
        return entry

    def _reset_breaker_state(self, service: str) -> None:
        with self.state.update() as st:
            st.circuit_breakers.pop(service, None)

    def reset_circuit_breaker(self, service: str) -> None:
        """Manually clear an open circuit breaker for ``service``."""
        self._reset_breaker_state(service)

    def _stamp_host_receipt(self, env: str, service: str, commit: str | None, image: str) -> None:
        try:
            r_path = receipt_path(env, self.config.receipts_dir)
            if not r_path.is_file():
                return
            current = json.loads(r_path.read_text(encoding="utf-8"))
            if not isinstance(current, Mapping):
                return
            stamped = stamp_receipt(current, name=service, commit=commit, image=image)
            if stamped is not None:
                atomic_write_json(r_path, stamped, mode=0o644)
        except (OSError, ValueError):
            pass

    def _swap_service_and_siblings(
        self,
        manifest: HostManifest,
        target: BuildTargetSpec,
        built_image: str,
        commit: str | None,
    ) -> list[dict[str, str]]:
        specs_by_name = {c.name: c for c in manifest.containers}
        names = [target.service, *target.siblings]
        swapped: list[dict[str, str]] = []
        for cname in names:
            spec = specs_by_name.get(cname)
            if spec is None:
                continue
            raw = container_spec_to_dict(spec)
            raw["zero_downtime"] = target.zero_downtime and spec.zero_downtime
            outcome = swap_container(
                raw,
                image=built_image,
                client=self.reconciler.docker_client,
                config=self.config.reconciler_config,
            )
            self._stamp_host_receipt(
                manifest.env or self.config.env,
                cname,
                commit,
                built_image,
            )
            swapped.append({"name": cname, "status": outcome, "image": built_image})
        return swapped

    def handle_github_webhook(
        self,
        headers: Mapping[str, str],
        body: bytes,
    ) -> dict[str, Any]:
        """Process a GitHub push webhook with HMAC verification, dedup, and held-build handling."""
        delivery_id = _get_header(headers, "X-GitHub-Delivery")
        signature = _get_header(headers, "X-Hub-Signature-256")

        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError("invalid JSON webhook payload") from exc
        if not isinstance(payload, Mapping):
            raise ValueError("webhook payload must be a JSON object")

        manifest = self._current_manifest()
        if manifest is None:
            return {"ok": False, "status": "no_manifest", "error": "no active host manifest"}

        repo_obj = payload.get("repository")
        repo_name = (
            str(repo_obj.get("full_name") or repo_obj.get("clone_url") or "")
            if isinstance(repo_obj, Mapping)
            else str(payload.get("repo") or "")
        )
        ref = str(payload.get("ref") or "")
        branch = ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else ref
        commit = str(payload.get("after") or payload.get("commit") or "").strip()

        target = self._match_target(manifest, repo_name, branch)
        if target is None:
            # Verify against default secret if present so unauthenticated probes are rejected
            default_secret = self.config.github_webhook_secrets.get("default", "")
            if default_secret and not verify_github_signature(body, signature, default_secret):
                raise WebhookAuthError("invalid GitHub webhook signature")
            return {
                "ok": True,
                "status": "ignored",
                "reason": f"no build target matching {repo_name!r}@{branch!r}",
            }

        secret = self._resolve_webhook_secret(target)
        if not verify_github_signature(body, signature, secret):
            raise WebhookAuthError(
                f"invalid GitHub webhook signature for service {target.service!r}"
            )

        with self.state.host_lock():
            if delivery_id:
                st = self.state.load()
                if delivery_id in st.seen_deliveries:
                    return {
                        "ok": True,
                        "status": "duplicate",
                        "delivery_id": delivery_id,
                        "service": target.service,
                    }
                with self.state.update() as mut:
                    mut.seen_deliveries.append(delivery_id)

            is_open, cb_info = self._is_circuit_open(target.service)
            if is_open:
                self.telemetry.record_build(target.service, "circuit_open")
                return {
                    "ok": False,
                    "status": "circuit_open",
                    "service": target.service,
                    "consecutive_failures": cb_info.get("consecutive_failures"),
                    "error": (
                        f"circuit breaker open for {target.service!r} after "
                        f"{cb_info.get('consecutive_failures')} consecutive failures"
                    ),
                }

            # Detect M123/01 held-build race: bay.toml changed in the pushed commit
            # before the fleet manifest caught up with the new toml hash.
            incoming_toml_hash = str(payload.get("toml_hash") or "").strip()
            bay_toml_changed = bool(payload.get("bay_toml_changed", False))
            if not bay_toml_changed and incoming_toml_hash and target.held_toml_hash:
                bay_toml_changed = incoming_toml_hash != target.held_toml_hash

            try:
                built_image = self._build_runner(target, commit)
            except Exception as exc:  # noqa: BLE001
                cb = self._record_build_failure(
                    target.service, f"{type(exc).__name__}: {exc}", commit
                )
                return {
                    "ok": False,
                    "status": "build_failed",
                    "service": target.service,
                    "commit": commit,
                    "error": f"{type(exc).__name__}: {exc}",
                    "consecutive_failures": cb["consecutive_failures"],
                }

            if bay_toml_changed:
                # Hold swap cleanly without stranding the freshly built image:
                # store the epoch so the next manifest apply auto-promotes it!
                epoch = {
                    "service": target.service,
                    "manifest_commit": manifest.fleet_commit,
                    "built_commit": commit,
                    "built_image": built_image,
                    "held_toml_hash": incoming_toml_hash or target.held_toml_hash,
                    "status": "held_build_ready",
                    "updated_at": _now_rfc3339(),
                }
                with self.state.update() as st:
                    st.active_build_epochs[target.service] = epoch
                self._reset_breaker_state(target.service)
                self.telemetry.record_build(target.service, "held")
                return {
                    "ok": True,
                    "status": "held_build_ready",
                    "service": target.service,
                    "manifest_commit": manifest.fleet_commit,
                    "built_commit": commit,
                    "built_image": built_image,
                    "held_toml_hash": epoch["held_toml_hash"],
                }

            try:
                swapped = self._swap_service_and_siblings(manifest, target, built_image, commit)
            except Exception as exc:  # noqa: BLE001
                cb = self._record_build_failure(
                    target.service, f"{type(exc).__name__}: {exc}", commit
                )
                return {
                    "ok": False,
                    "status": "swap_failed",
                    "service": target.service,
                    "commit": commit,
                    "error": f"{type(exc).__name__}: {exc}",
                    "consecutive_failures": cb["consecutive_failures"],
                }

            with self.state.update() as st:
                st.active_build_epochs[target.service] = {
                    "service": target.service,
                    "manifest_commit": manifest.fleet_commit,
                    "built_commit": commit,
                    "built_image": built_image,
                    "held_toml_hash": target.held_toml_hash,
                    "status": "synced",
                    "updated_at": _now_rfc3339(),
                }
            self._reset_breaker_state(target.service)
            self.telemetry.record_build(target.service, "ok")
            return {
                "ok": True,
                "status": "deployed",
                "service": target.service,
                "commit": commit,
                "image": built_image,
                "swapped": swapped,
            }

    def reconcile_held_builds(self, manifest: HostManifest) -> list[dict[str, Any]]:
        """Auto-promote any ``held_build_ready`` epochs whose manifest has caught up."""
        promoted: list[dict[str, Any]] = []
        with self.state.host_lock():
            st = self.state.load()
            targets_by_svc = {t.service: t for t in manifest.build_targets}
            for service, epoch in list(st.active_build_epochs.items()):
                if epoch.get("status") != "held_build_ready":
                    continue
                target = targets_by_svc.get(service)
                if target is None:
                    continue
                held_hash = str(epoch.get("held_toml_hash") or "")
                manifest_caught_up = (
                    (bool(held_hash) and target.held_toml_hash == held_hash)
                    or (
                        bool(manifest.fleet_commit)
                        and manifest.fleet_commit != str(epoch.get("manifest_commit") or "")
                    )
                )
                if not manifest_caught_up:
                    continue

                built_image = str(epoch.get("built_image") or "")
                built_commit = str(epoch.get("built_commit") or "")
                if not built_image:
                    continue
                swapped = self._swap_service_and_siblings(
                    manifest, target, built_image, built_commit or None
                )
                with self.state.update() as mut:
                    mut.active_build_epochs[service] = {
                        **epoch,
                        "manifest_commit": manifest.fleet_commit,
                        "held_toml_hash": target.held_toml_hash,
                        "status": "synced",
                        "updated_at": _now_rfc3339(),
                    }
                self.telemetry.record_build(service, "promoted")
                promoted.append(
                    {
                        "service": service,
                        "status": "promoted",
                        "built_commit": built_commit,
                        "built_image": built_image,
                        "swapped": swapped,
                    }
                )
        return promoted

    def handle_pull_image(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Pull a prebuilt image and swap the target service via ``bay_reconcile.swap``."""
        service = str(payload.get("service") or "").strip()
        image = str(payload.get("image") or "").strip()
        commit = str(payload.get("commit") or "").strip() or None
        if not service or not image:
            raise ValueError("pull-image payload requires 'service' and 'image'")

        manifest = self._current_manifest()
        if manifest is None:
            return {"ok": False, "status": "no_manifest", "error": "no active host manifest"}

        spec = next((c for c in manifest.containers if c.name == service), None)
        if spec is None:
            return {
                "ok": False,
                "status": "not_found",
                "error": f"service {service!r} not in active manifest",
            }

        with self.state.host_lock():
            is_open, cb_info = self._is_circuit_open(service)
            if is_open:
                return {
                    "ok": False,
                    "status": "circuit_open",
                    "service": service,
                    "consecutive_failures": cb_info.get("consecutive_failures"),
                }
            try:
                self.reconciler.docker_client.pull(image)
                outcome = swap_container(
                    container_spec_to_dict(spec),
                    image=image,
                    client=self.reconciler.docker_client,
                    config=self.config.reconciler_config,
                )
            except Exception as exc:  # noqa: BLE001
                cb = self._record_build_failure(
                    service, f"{type(exc).__name__}: {exc}", commit or ""
                )
                return {
                    "ok": False,
                    "status": "swap_failed",
                    "service": service,
                    "error": f"{type(exc).__name__}: {exc}",
                    "consecutive_failures": cb["consecutive_failures"],
                }

            self._stamp_host_receipt(manifest.env or self.config.env, service, commit, image)
            self._reset_breaker_state(service)
            self.telemetry.record_build(service, "pulled")
            return {
                "ok": True,
                "status": "deployed",
                "service": service,
                "image": image,
                "commit": commit,
                "detail": outcome,
            }
