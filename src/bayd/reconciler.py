"""HostReconciler: the core Bay v3 host reconciliation engine.

Connects signed, per-box-encrypted :class:`bay_spec.models.HostManifest`
manifests directly to the proven ``bay_reconcile`` planner/executor core
(fail-closed canary swaps, rename-to-rollback recreates, v2-compatible deploy
receipts) plus Traefik dynamic config updates, pluggable host hooks, crash
forensics, and zero-restart v2 adoption verification.
"""
from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from bay_reconcile.docker_client import DockerClient
from bay_reconcile.executor import execute
from bay_reconcile.images import (
    commit_from_labels,
    commit_from_tags,
    own_commit_tags,
    resolved_image,
)
from bay_reconcile.models import (
    CanarySwap,
    ContainerSpec,
    ContainerState,
    Create,
    ExecutionReport,
    NoOp,
    ReconcilerConfig,
    Recreate,
    action_target,
)
from bay_reconcile.planner import describe, plan
from bay_reconcile.receipt import build_receipt, receipt_path, write_receipt
from bay_spec.models import (
    BackupTargetSpec,
    ConfigFileSpec,
    EgressRuleSpec,
    EnvFileSpec,
    HostManifest,
    JobSpec,
    LogArchiveSpec,
    compute_env_sha256,
    container_spec_to_dict,
    render_env_file,
)
from bay_spec.secrets import SecretDecryptionError, decrypt_secrets_for_box
from bay_spec.signing import verify_manifest_any
from bay_spec.traefik import compile_traefik_dynamic_config

from .config import BaydConfig
from .forensics import (
    ForensicBundle,
    capture_forensics,
    is_sensitive_key,
    raw_exit_status,
    scrub_logs,
)
from .state import StateStore, atomic_write_bytes
from .telemetry import TelemetryRegistry

BAYD_VERSION = "3.0.0"

_SETTLE_POLL_SECONDS = 0.5
#: Docker does not start a container again after exit code 0 under these policies, so
#: that exit is the normal end of a one-shot container.
_ONE_SHOT_POLICIES = frozenset({"", "no", "on-failure"})
_MAX_ENV_FILE_BYTES = 1024 * 1024

StreamCallback = Callable[[dict[str, Any]], None]


class SignatureVerificationError(PermissionError):
    """Raised when a manifest fails Ed25519 signature verification."""


ManifestVerificationError = SignatureVerificationError


class ManifestRefusedError(RuntimeError):
    """The manifest is authentic, but this host must not apply it (HTTP 409)."""

    def __init__(self, message: str, **details: str) -> None:
        super().__init__(message)
        self.details = details


class HostHooks(Protocol):
    """Pluggable host-level side effects (systemd timers, backups, nftables egress)."""

    def sync_jobs(self, jobs: Sequence[JobSpec]) -> dict[str, Any]: ...

    def sync_backups(self, backups: Sequence[BackupTargetSpec]) -> dict[str, Any]: ...

    def sync_egress(self, rules: Sequence[EgressRuleSpec]) -> dict[str, Any]: ...

    def sync_log_archives(self, archives: Sequence[LogArchiveSpec]) -> dict[str, Any]: ...


def _parse_mode(mode_str: str, default: int) -> int:
    try:
        return int(mode_str, 8)
    except (ValueError, TypeError):
        return default


def _resolve_target_path(raw_path: str, base_dir: Path) -> Path:
    path = Path(raw_path)
    return path if path.is_absolute() else base_dir / path


def _now_rfc3339() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _emit(stream_cb: StreamCallback | None, event: str, **fields: Any) -> None:
    """Send one progress event. A reader that went away must not stop an apply half way."""
    if stream_cb is None:
        return
    try:
        stream_cb({"event": event, "timestamp": _now_rfc3339(), **fields})
    except OSError:
        pass


def _env_file_values(path: Path) -> list[str]:
    """The values in one ``KEY=VALUE`` file. A file that cannot be read has none."""
    try:
        if not path.is_file() or path.stat().st_size > _MAX_ENV_FILE_BYTES:
            return []
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    values: list[str] = []
    for line in text.splitlines():
        key, sep, value = line.strip().partition("=")
        if not sep or key.startswith("#"):
            continue
        bare = value.strip().strip("\"'")
        # The v2 role writes ``$`` as ``$$`` for Docker Compose.
        values += [value, bare, bare.replace("$$", "$")]
    return values


class HostReconciler:
    """Reconciles a :class:`HostManifest` onto the local Docker host."""

    def __init__(
        self,
        config: BaydConfig,
        docker_client: DockerClient,
        state: StateStore,
        telemetry: TelemetryRegistry,
        host_hooks: HostHooks | None = None,
    ) -> None:
        self.config = config
        self.docker_client = docker_client
        self.state = state
        self.telemetry = telemetry
        self.host_hooks = host_hooks
        loaded = self.state.load()
        self._traefik_config: dict[str, Any] = (
            dict(loaded.traefik_config)
            if loaded.traefik_config
            else {"http": {"routers": {}, "services": {}, "middlewares": {}}}
        )

    def get_traefik_config(self) -> dict[str, Any]:
        """Return the current Traefik v3 HTTP provider dynamic configuration."""
        return dict(self._traefik_config)

    def _verify_signature(self, manifest: HostManifest) -> str:
        signers = self.config.authorized_signers
        fallback = self.config.signing_public_key_b64 or ""
        has_keys = bool(signers) or bool(fallback)

        if not self.config.require_signed_manifests and not has_keys:
            return ""
        if not has_keys:
            raise ManifestVerificationError(
                "signed manifests required but no signing keys are configured "
                "(authorized_signers and signing_public_key_b64 are empty)"
            )
        if not self.config.require_signed_manifests and not manifest.signature:
            return ""
        ok, verified_signer = verify_manifest_any(
            manifest,
            signers,
            fallback_public_key_b64=fallback,
        )
        if not ok:
            raise ManifestVerificationError(
                f"manifest {manifest.manifest_id!r} failed Ed25519 signature verification"
            )
        return verified_signer

    def check_manifest(
        self,
        manifest: HostManifest,
        *,
        will_apply: bool = False,
        remove_orphans: bool = False,
    ) -> str:
        """Refuse a manifest that this host must not use. Returns the verified signer.

        Every box of a fleet accepts the same signers, so a good signature does not say
        for which box the manifest is. With one tunnel open, the manifests of all boxes
        can reach one bayd. Reads the config only: no Docker call, no file.
        """
        signer = self._verify_signature(manifest)
        own_box = self.config.box_name
        if own_box and manifest.box_name and manifest.box_name != own_box:
            raise ManifestRefusedError(
                f"manifest {manifest.manifest_id!r} is for box {manifest.box_name!r}, "
                f"but this bayd runs on box {own_box!r}; nothing was changed",
                manifest_box=manifest.box_name,
                box=own_box,
            )
        if will_apply and remove_orphans and not manifest.containers:
            raise ManifestRefusedError(
                f"manifest {manifest.manifest_id!r} lists no containers and asks to remove "
                "orphans, which would remove every managed container on this box; "
                "nothing was changed"
            )
        if manifest.env != self.config.env:
            # Not an error: the role writes "prod" when deploy_env is unset, so a refusal
            # could lock out a box that works today.
            print(
                f"bayd: warning: manifest {manifest.manifest_id!r} is for env "
                f"{manifest.env!r}, but this bayd is configured for {self.config.env!r}",
                file=sys.stderr,
                flush=True,
            )
        return signer

    def known_secret_values(
        self,
        *,
        container: str = "",
        manifest: HostManifest | None = None,
    ) -> tuple[str, ...]:
        """Env values this box knows, so that logs and errors can be scrubbed literally.

        They come from the env files on disk, from the env files of ``manifest`` (default:
        the current one), and from the secret-like keys of the running ``container``. The
        last source covers a container that a v2 deploy made. Never raises.
        """
        values: list[str] = []
        try:
            if manifest is None:
                stored = self.state.load().current_manifest
                manifest = HostManifest.from_dict(stored) if stored else None
            if manifest is not None:
                for env_spec in manifest.env_files:
                    values += _env_file_values(
                        _resolve_target_path(env_spec.path, self.config.env_dir)
                    )
                for env_map in self._resolve_env_files(manifest).values():
                    values += env_map.values()
        except Exception:  # noqa: BLE001 - a bad key must not stop the scrub of the rest
            pass
        try:
            for path in self.config.env_dir.glob("*.env"):
                values += _env_file_values(path)
        except OSError:
            pass
        if container:
            try:
                running_env = self.docker_client.inspect(container).env or {}
            except Exception:  # noqa: BLE001 - only an extra source
                running_env = {}
            values += [str(v) for k, v in running_env.items() if is_sensitive_key(k)]
        return tuple({v for v in values if v})

    def error_text(self, exc: BaseException, *, secrets: Iterable[str] | None = None) -> str:
        """``<type>: <message>`` with the secrets of this box removed."""
        known = self.known_secret_values() if secrets is None else secrets
        return scrub_logs(f"{type(exc).__name__}: {exc}", extra_secrets=known)

    def _resolve_env_files(self, manifest: HostManifest) -> dict[str, dict[str, str]]:
        """Decrypt per-box encrypted env payloads (or read plaintext) in memory only."""
        expected_box = self.config.box_name or manifest.box_name
        resolved: dict[str, dict[str, str]] = {}
        for env_spec in manifest.env_files:
            if env_spec.encrypted_box_payload is not None:
                if not self.config.box_private_key_b64:
                    raise SecretDecryptionError(
                        f"encrypted env file for {env_spec.service!r} cannot be decrypted: "
                        "box_private_key_b64 is not configured"
                    )
                values = decrypt_secrets_for_box(
                    env_spec.encrypted_box_payload,
                    self.config.box_private_key_b64,
                    expected_box=expected_box,
                )
            else:
                values = dict(env_spec.plaintext)
            if env_spec.sha256:
                actual = compute_env_sha256(values)
                if actual != env_spec.sha256:
                    raise SecretDecryptionError(
                        f"env digest mismatch for {env_spec.service!r}: "
                        f"expected {env_spec.sha256[:12]}, got {actual[:12]}"
                    )
            resolved[env_spec.service] = values
        return resolved

    def _merge_runtime_env(
        self,
        containers: Sequence[ContainerSpec],
        resolved_envs: Mapping[str, Mapping[str, str]],
    ) -> tuple[ContainerSpec, ...]:
        """Attach decrypted env values onto runtime specs without altering config_hash."""
        if not resolved_envs:
            return tuple(containers)
        names = {spec.name for spec in containers}
        out: list[ContainerSpec] = []
        for spec in containers:
            env_values = resolved_envs.get(spec.name)
            if env_values is None:
                # Replicas are "<service>-1", "<service>-2" and so on, with no container
                # named "<service>". Any other name that ends in a number is a service of
                # its own, and it must not get the secrets of "<service>".
                base_name, sep, suffix = spec.name.rpartition("-")
                if (
                    sep
                    and suffix.isdigit()
                    and base_name not in names
                    and f"{base_name}-1" in names
                ):
                    env_values = resolved_envs.get(base_name)
            if env_values and not spec.env:
                out.append(replace(spec, env=dict(env_values)))
            else:
                out.append(spec)
        return tuple(out)

    def _write_env_files(
        self,
        env_specs: Sequence[EnvFileSpec],
        resolved_envs: Mapping[str, Mapping[str, str]],
    ) -> list[str]:
        written: list[str] = []
        for env_spec in env_specs:
            values = resolved_envs.get(env_spec.service, {})
            target = _resolve_target_path(env_spec.path, self.config.env_dir)
            mode = _parse_mode(env_spec.mode, 0o600)
            atomic_write_bytes(target, render_env_file(values).encode("utf-8"), mode=mode)
            written.append(str(target))
        return written

    def _write_config_files(self, config_specs: Sequence[ConfigFileSpec]) -> list[str]:
        written: list[str] = []
        for cfg_spec in config_specs:
            target = _resolve_target_path(cfg_spec.path, self.config.config_dir)
            mode = _parse_mode(cfg_spec.mode, 0o644)
            atomic_write_bytes(target, cfg_spec.content.encode("utf-8"), mode=mode)
            written.append(str(target))
        return written

    def _collect_commit_tags(
        self,
        observed: Mapping[str, ContainerState],
    ) -> dict[str, list[str]]:
        tags_of = getattr(self.docker_client, "image_tags", None)
        if not callable(tags_of):
            return {}
        out: dict[str, list[str]] = {}
        for name, state in observed.items():
            if not state.exists or not state.image_id or not state.image:
                continue
            try:
                refs = list(tags_of(state.image_id))
                commit_tags = own_commit_tags(refs, state.image)
                if commit_tags:
                    out[name] = commit_tags
            except Exception:  # noqa: BLE001 - inspect telemetry must not raise
                continue
        return out

    def _state_after(
        self,
        containers: Sequence[ContainerSpec],
    ) -> tuple[dict[str, ContainerState], dict[str, dict[str, object]]]:
        try:
            observed = self.docker_client.observe(self.config.managed_label)
        except Exception:  # noqa: BLE001
            return {}, {}
        lookup = getattr(self.docker_client, "image_id", None)
        tags_of = getattr(self.docker_client, "image_tags", None)
        state_map: dict[str, dict[str, object]] = {}
        for spec in containers:
            current = observed.get(spec.name)
            if current is None or not current.exists:
                continue
            commit = commit_from_labels(current.labels)
            source: str | None = "label" if commit else None
            image = resolved_image(spec.image, commit, current.image_id, lookup)
            tags: list[str] | None = None
            if commit is None and callable(tags_of) and current.image_id:
                try:
                    refs = list(tags_of(current.image_id))
                except Exception:  # noqa: BLE001
                    refs = None
                if refs is not None:
                    tags = own_commit_tags(refs, spec.image)
                    tagged = commit_from_tags(refs, spec.image)
                    if tagged is not None:
                        commit, image = tagged
                        source = "tag"
            state_map[spec.name] = {
                "status": current.status,
                "health": current.health,
                "commit": commit,
                "commit_source": source,
                "commit_tags": tags,
                "image": image,
            }
        return observed, state_map

    def inspect(self, env: str | None = None) -> dict[str, Any]:
        """Return receipt, live container states, commit tags, bayd_version, and adoption status."""
        target_env = env or self.config.env
        observed = self.docker_client.observe(self.config.managed_label)
        self.telemetry.update_container_states(observed)
        commit_tags = self._collect_commit_tags(observed)

        receipt: dict[str, Any] | None = None
        try:
            r_path = receipt_path(target_env, self.config.receipts_dir)
            if r_path.is_file():
                parsed = json.loads(r_path.read_text(encoding="utf-8"))
                if isinstance(parsed, Mapping):
                    receipt = dict(parsed)
        except (OSError, ValueError):
            receipt = None

        st = self.state.load()
        containers_summary: dict[str, dict[str, Any]] = {}
        for name, cstate in sorted(observed.items()):
            if not cstate.exists:
                continue
            containers_summary[name] = {
                "image": cstate.image,
                "status": cstate.status,
                "health": cstate.health,
                "managed": cstate.managed,
                "config_hash": cstate.config_hash,
                "restart_count": cstate.restart_count,
                "image_drifted": cstate.image_drifted,
                "commit_tags": commit_tags.get(name, []),
            }

        return {
            "ok": True,
            "bayd_version": BAYD_VERSION,
            "box": self.config.box_name,
            "env": target_env,
            "receipt": receipt,
            "containers": containers_summary,
            "available_commit_tags": commit_tags,
            "adoption_status": st.adoption_report,
            "active_build_epochs": st.active_build_epochs,
            "circuit_breakers": st.circuit_breakers,
            "heartbeat": self.telemetry.dead_mans_switch_payload(
                box_name=self.config.box_name,
                env=target_env,
                bayd_version=BAYD_VERSION,
            ),
        }

    def plan(
        self,
        manifest: HostManifest,
        *,
        remove_orphans: bool = False,
    ) -> dict[str, Any]:
        """Verify signature, validate secrets in memory, and compute live reconcile plan."""
        started = time.monotonic()
        verified_signer = self.check_manifest(manifest)
        resolved_envs = self._resolve_env_files(manifest)
        desired = self._merge_runtime_env(manifest.containers, resolved_envs)

        observed = self.docker_client.observe(self.config.managed_label)
        self.telemetry.update_container_states(observed)
        the_plan = plan(desired, observed, remove_orphans=remove_orphans)
        described = describe(the_plan, desired, observed)

        noop_adopted_count = sum(
            1
            for action in the_plan.actions
            if isinstance(action, NoOp)
            and (obs := observed.get(action.name)) is not None
            and obs.exists
        )
        duration_ms = round((time.monotonic() - started) * 1000.0, 3)

        return {
            "ok": True,
            "manifest_id": manifest.manifest_id,
            "fleet_commit": manifest.fleet_commit,
            "verified_signer": verified_signer,
            "box": manifest.box_name or self.config.box_name,
            "env": manifest.env or self.config.env,
            "is_noop": the_plan.is_noop,
            "summary": the_plan.summary(),
            "noop_adopted_count": noop_adopted_count,
            "actions": [
                {"kind": type(a).__name__, "name": action_target(a)}
                for a in the_plan.actions
            ],
            "containers": described,
            "env_files_validated": len(resolved_envs),
            "traefik_routes_count": len(manifest.traefik_routes),
            "duration_ms": duration_ms,
        }

    def _run_hooks(self, manifest: HostManifest) -> dict[str, Any]:
        if self.host_hooks is None:
            # Not an error, or each manifest with a job would fail. It must be said, though:
            # nothing on this box runs these entries because of this apply.
            unsupported = {
                "jobs": len(manifest.jobs),
                "backups": len(manifest.backups),
                "egress": len(manifest.egress_rules),
                "log_archives": len(manifest.log_archives),
            }
            return {
                name: {"supported": False, "skipped": count}
                for name, count in unsupported.items()
                if count
            }
        hook_results: dict[str, Any] = {}
        hook_calls: tuple[tuple[str, Callable[[], dict[str, Any]]], ...] = (
            ("jobs", lambda: self.host_hooks.sync_jobs(manifest.jobs)),  # type: ignore[union-attr]
            (
                "backups",
                lambda: self.host_hooks.sync_backups(manifest.backups),  # type: ignore[union-attr]
            ),
            (
                "egress",
                lambda: self.host_hooks.sync_egress(manifest.egress_rules),  # type: ignore[union-attr]
            ),
            (
                "log_archives",
                lambda: self.host_hooks.sync_log_archives(manifest.log_archives),  # type: ignore[union-attr]
            ),
        )
        for name, fn in hook_calls:
            try:
                hook_results[name] = {"ok": True, "detail": fn()}
            except Exception as exc:  # noqa: BLE001 - capture hook error without crashing daemon
                hook_results[name] = {
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
        return hook_results

    def _crash_reason(self, spec: ContainerSpec) -> tuple[str, bool]:
        """Why ``spec`` counts as crashed (``""``: it does not), and if that is final."""
        try:
            state = self.docker_client.inspect(spec.name)
        except Exception:  # noqa: BLE001 - no answer is not a crash; the receipt reads again
            return "", False
        if not state.exists:
            return "the container is gone", True
        if state.restart_count > 0:
            return f"it restarted {state.restart_count} time(s) and is {state.status}", True
        if state.status in ("restarting", "dead"):
            return f"it is {state.status}", True
        if state.status == "exited":
            exit_code, oom_killed = raw_exit_status(self.docker_client, spec.name)
            if exit_code == 0 and spec.restart_policy.partition(":")[0] in _ONE_SHOT_POLICIES:
                return "", True
            code = "unknown" if exit_code is None else exit_code
            return f"it exited (code {code}{', out of memory' if oom_killed else ''})", True
        return "", state.health == "healthy"

    def _settle(self, report: ExecutionReport) -> ExecutionReport:
        """Mark each changed container that does not stay up as failed.

        ``done`` only says that Docker accepted the start. A process that ends one second
        later would otherwise give a good receipt and become the rollback target.
        """
        pending: dict[str, ContainerSpec] = {
            result.action.spec.name: result.action.spec
            for result in report.results
            if result.status == "done"
            and isinstance(result.action, Create | Recreate | CanarySwap)
        }
        crashed: dict[str, str] = {}
        deadline = time.monotonic() + self.config.apply_settle_seconds
        while pending:
            for name, spec in list(pending.items()):
                reason, final = self._crash_reason(spec)
                if reason:
                    crashed[name] = reason
                if final:
                    del pending[name]
            left = deadline - time.monotonic()
            if left <= 0:
                break
            if pending:
                time.sleep(min(_SETTLE_POLL_SECONDS, left))
        if not crashed:
            return report
        return replace(
            report,
            results=tuple(
                replace(
                    result,
                    status="failed",
                    detail=f"{result.detail}, but it did not stay up: "
                    f"{crashed[action_target(result.action)]}",
                )
                if result.status == "done" and action_target(result.action) in crashed
                else result
                for result in report.results
            ),
        )

    def apply(
        self,
        manifest: HostManifest,
        *,
        stream_cb: StreamCallback | None = None,
        remove_orphans: bool = False,
    ) -> dict[str, Any]:
        """Apply ``manifest`` atomically under the host lock with forensics & v2 receipt."""
        with self.state.host_lock():
            return self._apply_locked(
                manifest, stream_cb=stream_cb, remove_orphans=remove_orphans
            )

    def _apply_locked(
        self,
        manifest: HostManifest,
        *,
        stream_cb: StreamCallback | None = None,
        remove_orphans: bool = False,
    ) -> dict[str, Any]:
        """The body of :meth:`apply`. The caller holds the host lock, which must not nest."""
        started = time.monotonic()
        _emit(stream_cb, "verify", manifest_id=manifest.manifest_id)
        verified_signer = self.check_manifest(
            manifest, will_apply=True, remove_orphans=remove_orphans
        )

        _emit(stream_cb, "secrets", count=len(manifest.env_files))
        resolved_envs = self._resolve_env_files(manifest)
        desired = self._merge_runtime_env(manifest.containers, resolved_envs)

        _emit(
            stream_cb,
            "files",
            env_files=len(manifest.env_files),
            config_files=len(manifest.config_files),
        )
        # Read before the env files are replaced: the log of an old container can hold
        # the value that this apply rotates away.
        secret_values = {
            *self.known_secret_values(),
            *(value for env_map in resolved_envs.values() for value in env_map.values()),
        }
        written_env = self._write_env_files(manifest.env_files, resolved_envs)
        written_cfg = self._write_config_files(manifest.config_files)

        _emit(stream_cb, "plan", containers=len(desired))
        observed = self.docker_client.observe(self.config.managed_label)
        the_plan = plan(desired, observed, remove_orphans=remove_orphans)

        log_flush_names = frozenset(
            (la.container or la.service)
            for la in manifest.log_archives
            if la.flush_on_recreate
        )
        exec_cfg: ReconcilerConfig = replace(
            self.config.reconciler_config,
            log_flush=self.config.reconciler_config.log_flush | log_flush_names,
        )

        _emit(stream_cb, "execute", summary=the_plan.summary())
        executed = execute(the_plan, self.docker_client, config=exec_cfg)
        _emit(stream_cb, "settle")
        report = self._settle(executed)

        # Capture crash forensics for any failed container action
        forensic_bundles: list[ForensicBundle] = []
        for failed_res in report.failed:
            cname = action_target(failed_res.action)
            bundle = capture_forensics(
                self.docker_client,
                cname,
                failed_res.detail,
                manifest.fleet_commit,
                log_lines=self.config.max_log_lines,
                forensics_dir=self.config.forensics_dir,
                extra_secrets=secret_values,
                # Set by the executor for a canary, which it removed again.
                diagnostics=getattr(failed_res, "diagnostics", None),
            )
            forensic_bundles.append(bundle)
        if forensic_bundles:
            self.telemetry.record_forensic(len(forensic_bundles))

        # Update Traefik dynamic config in memory
        _emit(stream_cb, "traefik", routes=len(manifest.traefik_routes))
        traefik_cfg = compile_traefik_dynamic_config(manifest.traefik_routes)
        self._traefik_config = traefik_cfg

        # Invoke pluggable host hooks (systemd timers, backups, nftables egress)
        _emit(stream_cb, "hooks")
        hook_results = self._run_hooks(manifest)
        hooks_ok = all(bool(v.get("ok", True)) for v in hook_results.values())
        warnings = [
            f"{name}: {result['skipped']} entries skipped, this bayd does not run them"
            for name, result in hook_results.items()
            if result.get("supported") is False
        ]

        # Observe final state and write v2-compatible deploy receipt
        _emit(stream_cb, "receipt")
        final_observed, state_after = self._state_after(desired)
        self.telemetry.update_container_states(final_observed)

        overall_ok = report.ok and hooks_ok
        report_dict: dict[str, Any] = {
            "plan": the_plan.summary(),
            **report.to_dict(),
            # A container that crashed after its start was still changed.
            "changed": executed.to_dict()["changed"],
            "results": [
                {
                    "kind": type(res.action).__name__,
                    "name": action_target(res.action),
                    "status": res.status,
                    "detail": scrub_logs(res.detail, extra_secrets=secret_values),
                }
                for res in report.results
            ],
            "state": state_after,
        }
        target_env = manifest.env or self.config.env
        target_box = manifest.box_name or self.config.box_name or "unknown"
        meta: dict[str, Any] = {
            "env": target_env,
            "box": target_box,
            "framework_version": manifest.bay_version,
            "framework_commit": None,
            "fleet_commit": manifest.fleet_commit or None,
            "fleet_dirty": False,
            "reconcile_rc": 0 if overall_ok else 1,
        }
        bundle_for_receipt: dict[str, Any] = {
            "containers": [container_spec_to_dict(c) for c in manifest.containers],
        }
        receipt = build_receipt(
            meta=meta,
            bundle=bundle_for_receipt,
            report=report_dict,
        )
        r_path = receipt_path(target_env, self.config.receipts_dir)
        write_receipt(receipt, r_path)

        duration_s = round(time.monotonic() - started, 6)
        changed = bool(report_dict.get("changed", False))
        self.telemetry.record_reconcile(
            ok=overall_ok,
            duration_seconds=duration_s,
            changed=changed,
        )

        # Persist daemon state (keeping the last good manifest for instant rollback)
        with self.state.update() as st:
            st.record_applied(manifest.to_dict(), ok=overall_ok)
            st.traefik_config = traefik_cfg
            st.applied_history.append(
                {
                    "manifest_id": manifest.manifest_id,
                    "fleet_commit": manifest.fleet_commit,
                    "verified_signer": verified_signer,
                    "applied_at": _now_rfc3339(),
                    "ok": overall_ok,
                    "changed": changed,
                    "duration_seconds": duration_s,
                    "failed_containers": [
                        action_target(r.action) for r in report.failed
                    ],
                    "forensic_ids": [b.bundle_id for b in forensic_bundles],
                }
            )

        result: dict[str, Any] = {
            "ok": overall_ok,
            "changed": changed,
            "manifest_id": manifest.manifest_id,
            "fleet_commit": manifest.fleet_commit,
            "verified_signer": verified_signer,
            "plan": the_plan.summary(),
            "results": report_dict["results"],
            "written_env_files": written_env,
            "written_config_files": written_cfg,
            "traefik_routes_count": len(manifest.traefik_routes),
            "hooks": hook_results,
            "warnings": warnings,
            "forensics": [b.to_dict() for b in forensic_bundles],
            "receipt_path": str(r_path),
            "duration_seconds": duration_s,
        }
        _emit(stream_cb, "complete", ok=overall_ok, changed=changed)
        return result

    def adopt_v2(self, manifest: HostManifest) -> dict[str, Any]:
        """Non-destructive v2 adoption verifier: reports exact NoOp vs would-recreate diff."""
        verified_signer = self.check_manifest(manifest)
        resolved_envs = self._resolve_env_files(manifest)
        desired = self._merge_runtime_env(manifest.containers, resolved_envs)

        observed = self.docker_client.observe(self.config.managed_label)
        the_plan = plan(desired, observed, remove_orphans=False)
        described = describe(the_plan, desired, observed)
        desc_by_name = {str(entry["name"]): entry for entry in described}
        desired_by_name = {spec.name: spec for spec in desired}

        zero_restart_adopted: list[str] = []
        would_recreate: list[dict[str, Any]] = []
        for action in the_plan.actions:
            name = action_target(action)
            obs = observed.get(name)
            spec = desired_by_name.get(name)
            if isinstance(action, NoOp) and obs is not None and obs.exists:
                zero_restart_adopted.append(name)
            else:
                desc = desc_by_name.get(name, {})
                would_recreate.append(
                    {
                        "name": name,
                        "action": desc.get("action", type(action).__name__.lower()),
                        "reasons": desc.get("reasons", []),
                        "running_config_hash": obs.config_hash if obs else None,
                        "desired_config_hash": spec.config_hash if spec else None,
                        "running_image_id": obs.image_id if obs else None,
                        "local_image_id": obs.local_image_id if obs else None,
                        "image_drifted": bool(obs.image_drifted) if obs else False,
                    }
                )

        desired_names = set(desired_by_name)
        unmanaged_or_orphaned = sorted(
            name
            for name, obs in observed.items()
            if obs.exists and obs.managed and name not in desired_names
        )

        report: dict[str, Any] = {
            "ok": True,
            "manifest_id": manifest.manifest_id,
            "verified_signer": verified_signer,
            "checked_at": _now_rfc3339(),
            "all_zero_restart": len(would_recreate) == 0,
            "zero_restart_adopted": sorted(zero_restart_adopted),
            "would_recreate": would_recreate,
            "unmanaged_or_orphaned": unmanaged_or_orphaned,
        }
        with self.state.update() as st:
            st.adoption_report = report
        return report

    def rollback(self, *, stream_cb: StreamCallback | None = None) -> dict[str, Any]:
        """Apply the last good manifest before the current one again."""
        with self.state.host_lock():
            # Read under the lock: an apply that runs now can change the target.
            target = self.state.load().previous_manifest
            if not target:
                return {
                    "ok": False,
                    "error": "no previous manifest available for rollback",
                }
            prev = HostManifest.from_dict(target)
            result = self._apply_locked(prev, stream_cb=stream_cb)
        return {
            **result,
            "rolled_back_to": prev.manifest_id,
            "rolled_back_commit": prev.fleet_commit,
        }
