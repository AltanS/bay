"""HostBuilder: on-host webhook build & swap engine replacing rebuild.sh.

Verifies GitHub HMAC-SHA256 webhook signatures, deduplicates ``X-GitHub-Delivery``
events, resolves the M123/01 held-build race by tracking per-service
``manifest_commit`` vs ``built_commit`` epochs (auto-promoting ``held_build_ready``
builds once the fleet manifest catches up), enforces per-service circuit breakers,
and performs container swaps through ``bay_reconcile.swap`` / ``HostReconciler``.

The daemon has no build runner of its own yet. Without one, a push answers
``unsupported`` and changes nothing.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from bay_reconcile.models import ContainerSpec
from bay_reconcile.receipt import receipt_path, stamp_receipt
from bay_reconcile.swap import swap_container
from bay_spec.models import BuildTargetSpec, HostManifest, container_spec_to_dict

from .config import BaydConfig
from .reconciler import HostReconciler
from .state import StateStore, atomic_write_json
from .telemetry import TelemetryRegistry

BuildRunner = Callable[[BuildTargetSpec, str], str]
# (target, commit_sha) -> built image reference (e.g. "registry.example.com/app:abcdef123456")


#: Webhook results that a redelivery must not repeat. A failed build or swap and an open
#: breaker are not final: "Redeliver" in GitHub tries those again.
_FINAL_STATUSES = frozenset({"deployed", "held_build_ready", "ignored", "unsupported"})

_SCP_REPO_RE = re.compile(r"(?:[^@/\s]+@)?[^:/\s]+:(?!//)(?P<path>.+)")
_TAG_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_DIGEST_RE = re.compile(r"[A-Za-z][A-Za-z0-9+._-]*:[0-9a-fA-F]{32,}")


class WebhookAuthError(PermissionError):
    """Raised when a GitHub webhook signature is missing or invalid."""


class BuildUnsupportedError(RuntimeError):
    """This bayd has no build runner, so a push cannot be built here."""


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
    # As bytes: compare_digest raises on a str that is not ASCII.
    return hmac.compare_digest(
        expected.encode("ascii"), signature_header.encode("utf-8", "surrogateescape")
    )


def _default_build_runner(target: BuildTargetSpec, commit: str) -> str:
    # Never return an image name here: nothing built it, and the swap would stop the
    # running container for an image that does not exist.
    del commit
    raise BuildUnsupportedError(
        f"this bayd has no build runner, so {target.service!r} was not built; "
        "the webhook receiver of the git_deploy role builds pushes"
    )


def normalize_repo(raw: str) -> str:
    """``owner/name`` in lower case, from a clone URL, an SSH form or ``owner/name``."""
    text = raw.strip()
    if "://" in text:
        path = urlsplit(text).path
    elif (scp := _SCP_REPO_RE.fullmatch(text)) is not None:
        path = scp["path"]
    else:
        host, _, rest = text.partition("/")
        # "github.com/owner/name": a host has a dot, and the path still has two parts.
        path = rest if "." in host and "/" in rest.strip("/") else text
    return path.strip("/").lower().removesuffix(".git").rstrip("/")


def image_repository(reference: str) -> str:
    """The repository of an image reference, without its tag and digest.

    Only the last path part can hold a tag: in ``registry:5000/app`` the colon starts a
    port. Raises ``ValueError`` on a reference that does not parse.
    """
    name, at, digest = reference.partition("@")
    if at and not _DIGEST_RE.fullmatch(digest):
        raise ValueError(f"invalid image digest in {reference!r}")
    head, slash, last = name.rpartition("/")
    last, colon, tag = last.partition(":")
    if not last or (colon and not _TAG_RE.fullmatch(tag)):
        raise ValueError(f"invalid image reference {reference!r}")
    return f"{head}{slash}{last}"


def _swap_spec(spec: ContainerSpec) -> dict[str, Any]:
    """``spec`` in the dict form that ``bay_reconcile.swap`` loads.

    That loader reads the inventory keys: ``cpus`` as a number of cores, and ``shm_size``
    as a size string.
    """
    raw = container_spec_to_dict(spec)
    nano_cpus = raw.pop("nano_cpus")
    if nano_cpus:
        raw["cpus"] = nano_cpus / 1e9
    raw["shm_size"] = f"{spec.shm_size}b" if spec.shm_size else None
    raw["release"] = raw["release"] or None
    return raw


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
        # The role also writes this table with one entry for each repository.
        repo = normalize_repo(target.repo)
        for key, secret in secrets.items():
            if "/" in key and normalize_repo(key) == repo:
                return secret
        return secrets.get("default", "")

    def _match_targets(
        self,
        manifest: HostManifest,
        repo: str,
        branch: str,
    ) -> list[BuildTargetSpec]:
        """Every build target of ``repo`` at ``branch``. One repository can build several."""
        wanted = normalize_repo(repo)
        if not wanted:
            return []
        return [
            target
            for target in manifest.build_targets
            if normalize_repo(target.repo) == wanted and target.branch == branch
        ]

    def _verified_targets(
        self,
        targets: Sequence[BuildTargetSpec],
        body: bytes,
        signature: str,
    ) -> list[BuildTargetSpec]:
        """The targets whose own secret signed ``body``."""
        return [
            target
            for target in targets
            if verify_github_signature(body, signature, self._resolve_webhook_secret(target))
        ]

    def _require_any_signature(
        self, secrets: Iterable[str], body: bytes, signature: str
    ) -> None:
        if not any(verify_github_signature(body, signature, secret) for secret in secrets):
            raise WebhookAuthError("invalid GitHub webhook signature")

    def _runtime_specs(self, manifest: HostManifest) -> dict[str, ContainerSpec]:
        """The specs of ``manifest`` with their env. A sealed manifest has it in env files.

        The result holds secrets: never write it to the state, a receipt or a log.
        """
        resolved = self.reconciler._resolve_env_files(manifest)
        merged = self.reconciler._merge_runtime_env(manifest.containers, resolved)
        return {spec.name: spec for spec in merged}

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
            opened_at = prev.get("opened_at")
            # A failure after the cool-down opens the breaker again. A call that an open
            # breaker refused never gets here, so it cannot move the time forward.
            if failures >= self.config.circuit_breaker_threshold and (
                opened_at is None
                or now - float(opened_at) >= self.config.circuit_breaker_cooldown_seconds
            ):
                opened_at = now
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
        *,
        built_apart: frozenset[str] = frozenset(),
    ) -> list[dict[str, str]]:
        """Swap ``target`` and its siblings to ``built_image``.

        A sibling in ``built_apart`` has its own build of this push, so it is left out.
        """
        # All env first: a key that cannot decrypt must fail before the first swap.
        specs_by_name = self._runtime_specs(manifest)
        siblings = [name for name in target.siblings if name not in built_apart]
        swapped: list[dict[str, str]] = []
        for cname in [target.service, *siblings]:
            spec = specs_by_name.get(cname)
            if spec is None:
                continue
            raw = _swap_spec(spec)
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
        """Process a GitHub push webhook with HMAC verification, dedup, and held-build handling.

        One matching target gives its own result. With several, ``results`` holds one entry
        for each, and ``ok`` is true only when all of them are.
        """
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

        no_target = {
            "ok": True,
            "status": "ignored",
            "reason": f"no build target matching {repo_name!r}@{branch!r}",
        }
        targets = self._match_targets(manifest, repo_name, branch)
        not_a_push = self._not_a_push(headers, payload, commit)
        if not_a_push or not targets:
            # Also an "ignored" answer needs a good signature.
            self._require_any_signature(
                [self._resolve_webhook_secret(t) for t in targets]
                or self.config.github_webhook_secrets.values(),
                body,
                signature,
            )
            return {**no_target, "reason": not_a_push} if not_a_push else no_target
        if not self._verified_targets(targets, body, signature):
            names = ", ".join(repr(t.service) for t in targets)
            raise WebhookAuthError(f"invalid GitHub webhook signature for service {names}")

        with self.state.host_lock():
            # Read again: an apply that held the lock can have changed the specs, and a swap
            # with the old ones would undo it.
            manifest = self._current_manifest() or manifest
            matching = self._match_targets(manifest, repo_name, branch)
            targets = self._verified_targets(matching, body, signature)
            if not targets:
                return no_target

            seen = self.state.load().seen_deliveries if delivery_id else []
            if delivery_id in seen:
                return {
                    "ok": True,
                    "status": "duplicate",
                    "delivery_id": delivery_id,
                    "service": targets[0].service,
                }
            services = frozenset(t.service for t in targets)
            results: list[dict[str, Any]] = []
            done: list[str] = []
            for target in targets:
                # Set when an earlier try of this delivery finished some targets only.
                own_id = f"{delivery_id}:{target.service}"
                if delivery_id and own_id in seen:
                    result: dict[str, Any] = {
                        "ok": True,
                        "status": "duplicate",
                        "delivery_id": delivery_id,
                        "service": target.service,
                    }
                else:
                    result = self._build_target(
                        manifest,
                        target,
                        payload,
                        commit,
                        built_apart=services - {target.service},
                    )
                    if result["status"] in _FINAL_STATUSES:
                        done.append(own_id)
                results.append(result)
            if delivery_id and done:
                # GitHub uses one delivery ID for all webhooks of an event, so the plain ID
                # is stored only when no target is left, also none with another secret.
                all_final = all(r["status"] in {*_FINAL_STATUSES, "duplicate"} for r in results)
                with self.state.update() as st:
                    if all_final and len(targets) == len(matching):
                        st.seen_deliveries.append(delivery_id)
                    else:
                        st.seen_deliveries.extend(done)

        if len(results) == 1:
            return results[0]
        statuses = {str(r["status"]) for r in results}
        return {
            "ok": all(r["ok"] for r in results),
            "status": statuses.pop() if len(statuses) == 1 else "mixed",
            "commit": commit,
            "results": results,
        }

    @staticmethod
    def _not_a_push(headers: Mapping[str, str], payload: Mapping[str, Any], commit: str) -> str:
        """Why this event builds nothing, or ``""``. Callers may leave out the event header."""
        event = _get_header(headers, "X-GitHub-Event")
        if event and event != "push":
            return f"event {event!r} is not a push"
        if payload.get("deleted") is True or (commit and set(commit) == {"0"}):
            return "the push deletes the branch"
        return ""

    def _build_target(
        self,
        manifest: HostManifest,
        target: BuildTargetSpec,
        payload: Mapping[str, Any],
        commit: str,
        *,
        built_apart: frozenset[str],
    ) -> dict[str, Any]:
        """Build one target and swap or hold it. The caller holds the host lock."""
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
        except BuildUnsupportedError as exc:
            # Not a failed build: it must not open the breaker.
            self.telemetry.record_build(target.service, "unsupported")
            return {
                "ok": False,
                "status": "unsupported",
                "service": target.service,
                "commit": commit,
                "error": str(exc),
            }
        except Exception as exc:  # noqa: BLE001
            return self._failed("build_failed", target.service, commit, exc)

        if bay_toml_changed:
            # Hold swap cleanly without stranding the freshly built image:
            # store the epoch so the next manifest apply auto-promotes it!
            # Only the incoming hash: the old one of the target would match at once.
            epoch = {
                "service": target.service,
                "manifest_commit": manifest.fleet_commit,
                "built_commit": commit,
                "built_image": built_image,
                "held_toml_hash": incoming_toml_hash,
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
            swapped = self._swap_service_and_siblings(
                manifest, target, built_image, commit, built_apart=built_apart
            )
        except Exception as exc:  # noqa: BLE001
            return self._failed("swap_failed", target.service, commit, exc)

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

    def _failed(self, status: str, service: str, commit: str, exc: Exception) -> dict[str, Any]:
        """Count a failed build or swap, and say so. The text can hold env values."""
        error = self.reconciler.error_text(exc)
        breaker = self._record_build_failure(service, error, commit)
        return {
            "ok": False,
            "status": status,
            "service": service,
            "commit": commit,
            "error": error,
            "consecutive_failures": breaker["consecutive_failures"],
        }

    def reconcile_held_builds(self, manifest: HostManifest) -> list[dict[str, Any]]:
        """Promote each ``held_build_ready`` epoch whose manifest has caught up.

        Call it after an apply of ``manifest`` that went well. A swap that fails gives an
        entry with the status ``promote_failed`` and stays held: the apply is already done.
        """
        promoted: list[dict[str, Any]] = []
        with self.state.host_lock():
            st = self.state.load()
            current = st.current_manifest or {}
            if not st.current_ok or (
                current and str(current.get("manifest_id") or "") != manifest.manifest_id
            ):
                # The apply failed, or another one came between it and this call. That one
                # does its own promotion.
                return []
            ready = {
                target.service: (target, epoch)
                for target in manifest.build_targets
                if (epoch := st.active_build_epochs.get(target.service)) is not None
                and epoch.get("status") == "held_build_ready"
                and epoch.get("built_image")
                and self._caught_up(manifest, target, epoch)
                and not self._is_circuit_open(target.service)[0]
            }
            for service, (target, epoch) in ready.items():
                built_image = str(epoch["built_image"])
                built_commit = str(epoch.get("built_commit") or "")
                try:
                    swapped = self._swap_service_and_siblings(
                        manifest,
                        target,
                        built_image,
                        built_commit or None,
                        built_apart=frozenset(ready) - {service},
                    )
                except Exception as exc:  # noqa: BLE001 - the apply is already done
                    failure = self._failed("promote_failed", service, built_commit, exc)
                    promoted.append({**failure, "built_image": built_image})
                    continue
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

    @staticmethod
    def _caught_up(
        manifest: HostManifest, target: BuildTargetSpec, epoch: Mapping[str, Any]
    ) -> bool:
        """True when ``manifest`` has the ``bay.toml`` that the held build waits for."""
        held_hash = str(epoch.get("held_toml_hash") or "")
        if held_hash:
            return target.held_toml_hash == held_hash
        # The push did not say which hash it needs. A newer fleet commit is the only sign.
        return bool(manifest.fleet_commit) and manifest.fleet_commit != str(
            epoch.get("manifest_commit") or ""
        )

    def _require_signed_repository(
        self, manifest: HostManifest, spec: ContainerSpec, image: str
    ) -> None:
        """Refuse an image that the signed manifest does not name for this service.

        The caller of pull-image has only the API token. Without this check the token can
        run any image, with the secrets of the service.
        """
        allowed = {image_repository(spec.image)}
        for target in manifest.build_targets:
            if target.image_repo and spec.name in (target.service, *target.siblings):
                allowed.add(image_repository(target.image_repo))
        if image_repository(image) not in allowed:
            raise ValueError(
                f"image {image!r} is not allowed for service {spec.name!r}: the signed "
                f"manifest names {', '.join(sorted(allowed))}"
            )

    def handle_pull_image(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Pull a prebuilt image and swap the target service via ``bay_reconcile.swap``."""
        service = str(payload.get("service") or "").strip()
        image = str(payload.get("image") or "").strip()
        commit = str(payload.get("commit") or "").strip() or None
        if not service or not image:
            raise ValueError("pull-image payload requires 'service' and 'image'")

        # The manifest is read under the lock, so an apply cannot change it in between.
        with self.state.host_lock():
            manifest = self._current_manifest()
            if manifest is None:
                return {"ok": False, "status": "no_manifest", "error": "no active host manifest"}
            signed_spec = next((c for c in manifest.containers if c.name == service), None)
            if signed_spec is None:
                return {
                    "ok": False,
                    "status": "not_found",
                    "error": f"service {service!r} not in active manifest",
                }
            if self.config.require_signed_manifests:
                self._require_signed_repository(manifest, signed_spec, image)

            is_open, cb_info = self._is_circuit_open(service)
            if is_open:
                return {
                    "ok": False,
                    "status": "circuit_open",
                    "service": service,
                    "consecutive_failures": cb_info.get("consecutive_failures"),
                }
            try:
                raw = _swap_spec(self._runtime_specs(manifest)[service])
                self.reconciler.docker_client.pull(image)
                outcome = swap_container(
                    raw,
                    image=image,
                    client=self.reconciler.docker_client,
                    config=self.config.reconciler_config,
                )
            except Exception as exc:  # noqa: BLE001
                return self._failed("swap_failed", service, commit or "", exc)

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
