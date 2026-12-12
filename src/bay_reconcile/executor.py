"""Imperative shell: apply a Plan via a DockerClient.

The pure planner decided WHAT to do; this does it — concurrently within a
dependency phase (infra -> accessory -> service), with orphan removals last so a
linked accessory is up before the service that needs it. Every action
terminates in a recorded ActionResult (observability contract); a failure is
captured, not raised, so one bad container doesn't abort the rest.

CanarySwap runs the zero-downtime sequence: start a ``-new`` canary (identical
Traefik labels => load-balanced), health-gate it, stop+remove the old, rename
the canary into place. If the canary fails its health gate, it fails closed:
only the canary is torn down, the live container stays untouched, and the
action is recorded as ``failed``. Rescue fallback runs only if swap/rename
mechanics fail after the canary passed health checks and the old container was
already stopped.

Recreate uses rename-to-rollback: the old container is stopped and renamed
aside to ``<name>-bay-rollback`` instead of removed before ``create()``. If
``create()`` fails, the previous container is renamed back and started.
"""
from __future__ import annotations

import sys
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor

from .docker_client import DockerClient
from .models import (
    Action,
    ActionResult,
    CanarySwap,
    ContainerSpec,
    Create,
    ExecutionReport,
    NoOp,
    Plan,
    ReconcilerConfig,
    Recreate,
    Remove,
)

_PHASE_ORDER = {"infra": 0, "accessory": 1, "service": 2}
_ROLLBACK_SUFFIX = "-bay-rollback"


class _CanaryUnhealthy(RuntimeError):
    """Canary never reached a healthy state within the timeout."""


class ReleaseFailed(RuntimeError):
    """The spec's ``release`` command exited non-zero or ran out of time."""


def execute(
    plan: Plan,
    client: DockerClient,
    *,
    config: ReconcilerConfig | None = None,
    max_workers: int = 8,
) -> ExecutionReport:
    """Apply every action in ``plan`` and return a per-action report."""
    cfg = config or ReconcilerConfig()
    results: list[ActionResult] = [
        ActionResult(a, "skipped", "config-hash match")
        for a in plan.actions
        if isinstance(a, NoOp)
    ]

    changes = [a for a in plan.actions if isinstance(a, Create | Recreate | CanarySwap)]
    removes = [a for a in plan.actions if isinstance(a, Remove)]

    # Dependency phases: infra/accessories up before services that link them.
    for phase in (0, 1, 2):
        batch = [a for a in changes if _PHASE_ORDER.get(a.spec.type, 99) == phase]
        results.extend(_run_phase(batch, client, cfg, max_workers))

    # Orphan removals last.
    results.extend(_run_batch(list(removes), client, cfg, max_workers))
    return ExecutionReport(tuple(results))


def _run_phase(
    batch: Sequence[Action],
    client: DockerClient,
    cfg: ReconcilerConfig,
    max_workers: int,
) -> list[ActionResult]:
    """Run one dependency phase: canary swaps one at a time, the rest in parallel.

    A canary swap keeps the old container running until the new one is
    healthy, so for the length of its health wait it doubles that service's
    memory. Run several at once and those peaks add up. On 2026-09-18 three
    canaries started together on a 4 GB host whose swap was already full, the
    kernel killed one of them host-wide, and its rescue recreated the service
    with downtime. One at a time, the peak is the largest single service, not
    the sum. The other actions keep running in parallel first; a Recreate
    removes before it creates, so it adds no peak of its own.

    Results come back in plan order, whatever order they ran in.
    """
    canaries = [a for a in batch if isinstance(a, CanarySwap)]
    others = [a for a in batch if not isinstance(a, CanarySwap)]
    done = _run_batch(others, client, cfg, max_workers)
    done += _run_batch(canaries, client, cfg, 1)
    position = {id(a): i for i, a in enumerate(batch)}
    return sorted(done, key=lambda r: position[id(r.action)])


def _run_batch(
    actions: Sequence[Action],
    client: DockerClient,
    cfg: ReconcilerConfig,
    max_workers: int,
) -> list[ActionResult]:
    if not actions:
        return []
    out: list[ActionResult] = []
    with ThreadPoolExecutor(max_workers=min(max_workers, len(actions))) as pool:
        futures = {pool.submit(_apply, a, client, cfg): a for a in actions}
        for future in futures:
            action = futures[future]
            try:
                out.append(ActionResult(action, "done", future.result()))
            except Exception as exc:
                out.append(ActionResult(action, "failed", f"{type(exc).__name__}: {exc}"))
    return out


def _apply(action: Action, client: DockerClient, cfg: ReconcilerConfig) -> str:
    if isinstance(action, Create):
        if not action.spec.build:
            client.pull(action.spec.image)
        _release(client, action.spec, cfg)
        client.create(action.spec)
        return f"created {action.spec.name}"
    if isinstance(action, CanarySwap):
        return _canary_swap(action.spec, client, cfg)
    if isinstance(action, Recreate):
        return _recreate(action.spec, client, cfg)
    if isinstance(action, Remove):
        _stop_then_remove(client, action.name, cfg)
        return f"removed {action.name}"
    return "noop"


def _release(client: DockerClient, spec: ContainerSpec, cfg: ReconcilerConfig) -> None:
    """Run ``spec.release`` in a one-shot container of the new image, or do nothing.

    Called after the pull and before anything stops the old container. A
    non-zero exit or a timeout raises :class:`ReleaseFailed`, which fails the
    action: the old container keeps serving and the receipt says ``failed``.
    """
    if not spec.release:
        return
    code, tail = client.run_release(spec, timeout=cfg.release_timeout)
    if code == 0:
        return
    what = (
        f"timed out after {cfg.release_timeout:g}s" if code is None else f"exited {code}"
    )
    detail = f"; last output: {tail[-500:]}" if tail else ""
    raise ReleaseFailed(f"release of {spec.name} {what}; the old container stays{detail}")


def _stop_then_remove(client: DockerClient, name: str, cfg: ReconcilerConfig) -> None:
    """Stop ``name`` gracefully, then remove it.

    A bare ``remove`` is a force remove, and Docker SIGKILLs the process. On
    2026-10-01 a recreate killed a running postgres that way and it came back
    with "database system was not properly shut down; automatic recovery in
    progress". Postgres replays its WAL; Redis or Valkey would lose every write
    since its last snapshot. ``stop`` sends the image's STOPSIGNAL (SIGINT for
    postgres) and waits ``stop_timeout`` seconds before Docker kills it anyway,
    so a hung process still goes. The remove stays forced for that case. Both
    calls are no-ops for a container that is already stopped or gone.
    """
    client.stop(name, timeout=cfg.stop_timeout)
    _flush_logs(client, name, cfg)
    client.remove(name)


def _flush_logs(client: DockerClient, name: str, cfg: ReconcilerConfig) -> None:
    """Archive the last log lines of ``name`` before it is removed (bay.toml ``logs``).

    Runs after the stop, so the lines of the shutdown are in the archive too,
    and before the remove, which deletes what Docker holds. Docker serves the
    logs of a stopped container until it is removed. Only for the containers in
    ``cfg.log_flush``. Best effort: a failure logs one line and the deploy goes
    on, because the old container must go either way.
    """
    if name not in cfg.log_flush:
        return
    try:
        client.flush_logs(
            f"{cfg.log_flush_unit}@{name}.service",
            timeout=cfg.log_flush_timeout,
            systemctl=cfg.log_flush_systemctl,
        )
    except Exception as exc:  # noqa: BLE001 - a flush must never fail a deploy
        print(
            f"bay_reconcile: log flush for {name} failed ({type(exc).__name__}: {exc}); "
            "lines since the last archiver run may be lost",
            file=sys.stderr,
        )


def _recreate(spec: ContainerSpec, client: DockerClient, cfg: ReconcilerConfig) -> str:
    """Replace ``spec.name`` using rename-to-rollback safety.

    Pulls and runs ``release`` while the old container keeps serving, stops it
    gracefully, flushes logs, and renames it to ``<name>-bay-rollback`` before
    creating the replacement. Removes the rollback copy only after ``create``
    succeeds; if ``create`` fails, renames the old container back and starts it
    (best-effort) before re-raising the original error.
    """
    name = spec.name
    rollback_name = f"{name}{_ROLLBACK_SUFFIX}"
    if not spec.build:
        client.pull(spec.image)
    _release(client, spec, cfg)
    client.stop(name, timeout=cfg.stop_timeout)
    _flush_logs(client, name, cfg)

    renamed = False
    try:
        client.rename(name, rollback_name)
        renamed = True
    except Exception:  # noqa: BLE001 - absent container or stale rollback
        try:
            client.remove(rollback_name)
            client.rename(name, rollback_name)
            renamed = True
        except Exception:  # noqa: BLE001 - old container did not exist or cannot rename
            try:
                client.remove(name)
            except Exception:  # noqa: BLE001
                pass

    try:
        client.create(spec)
    except Exception:
        if renamed:
            try:
                try:
                    client.rename(rollback_name, name)
                except Exception:  # noqa: BLE001 - 409 Conflict when failed replacement exists
                    client.remove(name)
                    client.rename(rollback_name, name)
                client.start(name)
            except Exception as restore_exc:  # noqa: BLE001 - never mask create error
                print(
                    f"bay_reconcile: failed to restore {rollback_name} to {name} "
                    f"({type(restore_exc).__name__}: {restore_exc})",
                    file=sys.stderr,
                )
        raise

    if renamed:
        try:
            client.remove(rollback_name)
        except Exception as remove_exc:  # noqa: BLE001 - new container is already live
            print(
                f"bay_reconcile: failed to remove rollback container {rollback_name} "
                f"({type(remove_exc).__name__}: {remove_exc})",
                file=sys.stderr,
            )
    return f"recreated {name}"


def _canary_failure_summary(client: DockerClient, name: str) -> str:
    """Summarize canary status/health/restarts before teardown."""
    try:
        state = client.inspect(name)
    except Exception:  # noqa: BLE001 - diagnostic only
        return ""
    if not state.exists:
        return " (container missing)"
    parts: list[str] = []
    if state.status:
        parts.append(f"status={state.status}")
    if state.health:
        parts.append(f"health={state.health}")
    if state.restart_count > 0:
        parts.append(f"restarts={state.restart_count}")
    return f" ({', '.join(parts)})" if parts else ""


def _canary_swap(spec: ContainerSpec, client: DockerClient, cfg: ReconcilerConfig) -> str:
    canary = f"{spec.name}{cfg.canary_suffix}"
    if not spec.build:
        client.pull(spec.image)
    # Before the try: a failed release must not touch the live container.
    _release(client, spec, cfg)
    client.create(spec, name_override=canary)
    old_stopped = False
    try:
        if not _wait_healthy(client, canary, cfg):
            summary = _canary_failure_summary(client, canary)
            raise _CanaryUnhealthy(f"{canary} did not become healthy{summary}")
        client.stop(spec.name, timeout=cfg.stop_timeout)
        old_stopped = True
        _flush_logs(client, spec.name, cfg)
        client.remove(spec.name)
        client.rename(canary, spec.name)
        return f"canary-swapped {spec.name}"
    except _CanaryUnhealthy:
        # Fail closed: tear down ONLY the unhealthy canary and keep the healthy
        # live container running untouched.
        _stop_then_remove(client, canary, cfg)
        raise
    except Exception as exc:
        if not old_stopped:
            # The live container was never stopped: clean up only the canary
            # and fail closed.
            _stop_then_remove(client, canary, cfg)
            raise
        # Rescue: swap/rename mechanics failed after the canary passed health
        # checks and the old container was already stopped/removed. Stop the
        # live canary gracefully and recreate so the service is not left absent.
        _stop_then_remove(client, canary, cfg)
        _stop_then_remove(client, spec.name, cfg)
        client.create(spec)
        return f"recreated {spec.name} (canary fallback: {type(exc).__name__})"


def _wait_healthy(client: DockerClient, name: str, cfg: ReconcilerConfig) -> bool:
    """Poll until the canary is healthy.

    Fails fast on an exited/dead container or crash loop (restart_count > 0).
    A container with no healthcheck passes once running. A transient
    'unhealthy'/'starting' is tolerated — we keep polling rather than fail on
    a single bad read (Docker 29 reports a brief unhealthy right after start).
    """
    poll = max(cfg.healthcheck_poll, 0.001)
    attempts = max(1, int(cfg.healthcheck_timeout / poll))
    for attempt in range(attempts):
        state = client.inspect(name)
        if not state.exists or state.status in ("exited", "dead"):
            return False
        if state.restart_count > 0:
            return False
        if state.health is None or state.health == "healthy":
            return True
        if attempt < attempts - 1:
            time.sleep(cfg.healthcheck_poll)
    return False
