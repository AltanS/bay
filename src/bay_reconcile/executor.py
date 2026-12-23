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
action is recorded as ``failed``. When the remove or the rename fails after the
old container was stopped, those two are tried again first; the rescue, which
gives up the healthy canary and creates once more, is the last step.

Recreate uses rename-to-rollback: the old container is stopped and renamed
aside to ``<name>-bay-rollback`` instead of removed before ``create()``. If
``create()`` fails, the previous container is renamed back and started.

A run can die between any two of these steps (a reboot, a kill). The next one
finds a ``<name>-new`` or a ``<name>-bay-rollback`` and has to treat it as what
it may be, the only good copy: neither goes before ``<name>`` itself runs.
"""
from __future__ import annotations

import math
import sys
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor

from .docker_client import DockerClient
from .models import (
    ROLLBACK_SUFFIX,
    Action,
    ActionResult,
    CanarySwap,
    ContainerSpec,
    ContainerState,
    Create,
    ExecutionReport,
    NoOp,
    Plan,
    ReconcilerConfig,
    Recreate,
    Remove,
    action_target,
)

_PHASE_ORDER = {"infra": 0, "accessory": 1, "service": 2}

#: How often, and after how many seconds each, the end of a swap is tried again.
_FINISH_ATTEMPTS = 2
_FINISH_WAIT = 0.5

#: Log lines kept of a failed canary.
_DIAGNOSTIC_LINES = 200


class _CanaryUnhealthy(RuntimeError):
    """Canary never reached a healthy state within the timeout."""


class _SwapRescueFailed(RuntimeError):
    """The swap failed after the old container stopped, and so did its rescue."""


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
    planned = frozenset(action_target(a) for a in plan.actions)

    # Dependency phases: infra/accessories up before services that link them.
    for phase in (0, 1, 2):
        batch = [a for a in changes if _PHASE_ORDER.get(a.spec.type, 99) == phase]
        results.extend(_run_phase(batch, client, cfg, max_workers, planned))

    # Orphan removals last, and only when every change worked. After a rename
    # in the fleet the orphan is the old container of a service whose new one
    # is part of this pass: with that one failed, the orphan is what serves.
    if any(r.status == "failed" for r in results):
        kept = "not removed: a change in this pass failed"
        results.extend(ActionResult(a, "skipped", kept) for a in removes)
    else:
        results.extend(_run_batch(list(removes), client, cfg, max_workers, planned))
    return ExecutionReport(tuple(results))


def _run_phase(
    batch: Sequence[Action],
    client: DockerClient,
    cfg: ReconcilerConfig,
    max_workers: int,
    planned: frozenset[str],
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
    done = _run_batch(others, client, cfg, max_workers, planned)
    done += _run_batch(canaries, client, cfg, 1, planned)
    position = {id(a): i for i, a in enumerate(batch)}
    return sorted(done, key=lambda r: position[id(r.action)])


def _run_batch(
    actions: Sequence[Action],
    client: DockerClient,
    cfg: ReconcilerConfig,
    max_workers: int,
    planned: frozenset[str],
) -> list[ActionResult]:
    if not actions:
        return []
    out: list[ActionResult] = []
    with ThreadPoolExecutor(max_workers=min(max_workers, len(actions))) as pool:
        futures = {pool.submit(_apply, a, client, cfg, planned): a for a in actions}
        for future in futures:
            action = futures[future]
            try:
                out.append(ActionResult(action, "done", future.result()))
            except Exception as exc:
                out.append(
                    ActionResult(
                        action,
                        "failed",
                        f"{type(exc).__name__}: {exc}",
                        diagnostics=getattr(exc, "diagnostics", None),
                    )
                )
    return out


def _apply(
    action: Action,
    client: DockerClient,
    cfg: ReconcilerConfig,
    planned: frozenset[str] = frozenset(),
) -> str:
    """Apply one action. ``planned`` names every container of the pass (see `_clear_canary`)."""
    if isinstance(action, Create):
        return _create(action.spec, client, cfg, planned)
    if isinstance(action, CanarySwap):
        return _canary_swap(action.spec, client, cfg, planned)
    if isinstance(action, Recreate):
        return _recreate(action.spec, client, cfg, planned)
    if isinstance(action, Remove):
        _stop_then_remove(client, action.name, cfg)
        return f"removed {action.name}"
    return "noop"


def _release(client: DockerClient, spec: ContainerSpec, cfg: ReconcilerConfig) -> None:
    """Run ``spec.release`` in a one-shot container of the new image, or do nothing.

    Called after the pull and before anything stops the old container. A
    non-zero exit or a timeout raises :class:`ReleaseFailed`, which fails the
    action: the old container keeps serving and the receipt says ``failed``.
    ``cfg.run_release`` False skips it (a rollback to the previous image).
    """
    if not spec.release or not cfg.run_release:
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


def _inspect(client: DockerClient, name: str) -> ContainerState | None:
    """The state of ``name``, or None when Docker did not answer.

    None is "unknown", never "absent": no caller removes a container on it.
    """
    try:
        return client.inspect(name)
    except Exception:  # noqa: BLE001 - the caller decides what unknown means
        return None


def _is_absent(state: ContainerState | None) -> bool:
    return state is not None and not state.exists


def _is_present(state: ContainerState | None) -> bool:
    return state is not None and state.exists


def _create(
    spec: ContainerSpec,
    client: DockerClient,
    cfg: ReconcilerConfig,
    planned: frozenset[str] = frozenset(),
) -> str:
    """Create ``spec.name``, which the box does not have.

    A rollback copy without its container means that an earlier recreate died
    half way. That copy is the last version that worked: it comes back when
    this create fails, and goes when it works.
    """
    name = spec.name
    if not spec.build:
        client.pull(spec.image)
    _release(client, spec, cfg)
    kept = _is_present(_inspect(client, f"{name}{ROLLBACK_SUFFIX}"))
    try:
        client.create(spec)
    except Exception:
        # A container that runs under the name now is not this create's: someone
        # else was faster, and the restore would force-remove it.
        now = _inspect(client, name)
        if kept and not (now is not None and now.running):
            _restore_rollback(client, name)
        raise
    if kept:
        _drop_rollback(client, name)
    _clear_canary(spec, client, cfg, planned)
    return f"created {name}"


def _recreate(
    spec: ContainerSpec,
    client: DockerClient,
    cfg: ReconcilerConfig,
    planned: frozenset[str] = frozenset(),
) -> str:
    """Replace ``spec.name`` using rename-to-rollback safety.

    Pulls and runs ``release`` while the old container keeps serving, stops it
    gracefully, flushes logs, and renames it to ``<name>-bay-rollback`` before
    creating the replacement. Removes the rollback copy only after ``create``
    succeeds; if ``create`` fails, renames the old container back and starts it
    (best-effort) before re-raising the original error.
    """
    name = spec.name
    rollback_name = f"{name}{ROLLBACK_SUFFIX}"
    if not spec.build:
        client.pull(spec.image)
    _release(client, spec, cfg)

    old = _inspect(client, name)
    kept = _is_present(_inspect(client, rollback_name))
    if _is_absent(old):
        pass  # nothing to stop; a rollback copy, if any, is the last good version
    elif kept and old is not None and old.status == "created":
        # An earlier recreate died before its new container started, so the
        # rollback copy is the good one and this container never ran.
        client.remove(name)
    else:
        if kept:
            # Stale: `name` itself is still there. Before the stop, so that an
            # error here leaves the old container serving.
            client.remove(rollback_name)
        client.stop(name, timeout=cfg.stop_timeout)
        _flush_logs(client, name, cfg)
        kept = _rename_aside(client, name)

    try:
        client.create(spec)
    except Exception:
        if kept:
            _restore_rollback(client, name)
        raise
    if kept:
        _drop_rollback(client, name)
    _clear_canary(spec, client, cfg, planned)
    return f"recreated {name}"


def _rename_aside(client: DockerClient, name: str) -> bool:
    """Rename the stopped ``name`` to its rollback name. True when a rollback copy exists.

    When Docker refuses and ``name`` is still there, starts it again and
    raises: the old container serves on, and nothing was removed.
    """
    rollback_name = f"{name}{ROLLBACK_SUFFIX}"
    try:
        client.rename(name, rollback_name)
        return True
    except Exception:
        if _is_absent(_inspect(client, name)):
            # It went away by itself, or the rename worked although it raised.
            return _is_present(_inspect(client, rollback_name))
        try:
            client.start(name)
        except Exception as start_exc:  # noqa: BLE001 - never mask the rename error
            print(
                f"bay_reconcile: failed to start {name} again after a failed rename "
                f"({type(start_exc).__name__}: {start_exc})",
                file=sys.stderr,
            )
        raise


def _restore_rollback(client: DockerClient, name: str) -> None:
    """Rename the rollback copy back to ``name`` and start it (best-effort)."""
    rollback_name = f"{name}{ROLLBACK_SUFFIX}"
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


def _drop_rollback(client: DockerClient, name: str) -> None:
    """Remove the rollback copy of a replaced container (best-effort)."""
    rollback_name = f"{name}{ROLLBACK_SUFFIX}"
    try:
        client.remove(rollback_name)
    except Exception as remove_exc:  # noqa: BLE001 - new container is already live
        print(
            f"bay_reconcile: failed to remove rollback container {rollback_name} "
            f"({type(remove_exc).__name__}: {remove_exc})",
            file=sys.stderr,
        )


def _clear_canary(
    spec: ContainerSpec, client: DockerClient, cfg: ReconcilerConfig, planned: frozenset[str]
) -> None:
    """Remove a leftover ``<name>-new`` once ``name`` runs again (best-effort).

    A canary carries the labels of its service, so a leftover takes a share of
    the traffic with whatever version it holds. The planner never lists it as
    an orphan, because it can be the only live copy; here ``name`` was just
    created. Only for a service, which is the only type with a canary, and
    never for a container that the pass itself manages under that name.
    """
    canary = f"{spec.name}{cfg.canary_suffix}"
    if spec.type != "service" or canary in planned:
        return
    if not _is_present(_inspect(client, canary)):
        return
    live = _inspect(client, spec.name)
    if live is None or not live.running:
        return
    _discard_canary(client, canary, cfg)


def _discard_canary(client: DockerClient, canary: str, cfg: ReconcilerConfig) -> None:
    """Stop and remove a canary (best-effort): what it was for has its result already."""
    try:
        _stop_then_remove(client, canary, cfg)
    except Exception as exc:  # noqa: BLE001 - never mask that result; the next swap clears it
        print(
            f"bay_reconcile: failed to remove {canary} ({type(exc).__name__}: {exc})",
            file=sys.stderr,
        )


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


def _canary_diagnostics(client: DockerClient, name: str) -> Mapping[str, object] | None:
    """What a failed canary looked like, read before it is removed. None when it is gone.

    ``log_tail`` is not scrubbed: see ``ActionResult.diagnostics``. The keys are
    those of bayd's forensic bundle. Of the raw inspect data only the exit code
    and the OOM flag are read, because the rest holds the environment.
    """
    state = _inspect(client, name)
    if state is None or not state.exists:
        return None
    exit_code: object = None
    oom_killed = False
    log_tail = ""
    inspect_raw = getattr(client, "inspect_raw", None)
    if inspect_raw is not None:
        try:
            raw_state = inspect_raw(name).get("State") or {}
            exit_code = raw_state.get("ExitCode")
            oom_killed = bool(raw_state.get("OOMKilled"))
        except Exception:  # noqa: BLE001 - diagnostic only
            pass
    logs = getattr(client, "logs", None)
    if logs is not None:
        try:
            log_tail = str(logs(name, tail=_DIAGNOSTIC_LINES))
        except Exception:  # noqa: BLE001 - diagnostic only
            pass
    return {
        "container_name": name,
        "status": state.status,
        "health": state.health,
        "restart_count": state.restart_count,
        "exit_code": exit_code,
        "oom_killed": oom_killed,
        "image": state.image,
        "config_hash": state.config_hash,
        "log_tail": log_tail,
    }


def _canary_swap(
    spec: ContainerSpec,
    client: DockerClient,
    cfg: ReconcilerConfig,
    planned: frozenset[str] = frozenset(),
) -> str:
    name = spec.name
    canary = f"{name}{cfg.canary_suffix}"
    leftover = _inspect(client, canary)
    if _is_present(leftover):
        # An earlier swap died half way, and its canary holds the name.
        live = _inspect(client, name)
        if live is None or not live.running:
            # The canary may be the only copy that serves, so it stays until
            # `name` runs again. There is no live `name` to protect with a
            # canary; the recreate clears the leftover after its create.
            return _recreate(spec, client, cfg, planned)
        _stop_then_remove(client, canary, cfg)

    if not spec.build:
        client.pull(spec.image)
    # Before the try: a failed release must not touch the live container.
    _release(client, spec, cfg)
    created = False
    old_stopped = False
    try:
        client.create(spec, name_override=canary)
        created = True
        if not _wait_healthy(client, canary, cfg):
            summary = _canary_failure_summary(client, canary)
            raise _CanaryUnhealthy(f"{canary} did not become healthy{summary}")
        client.stop(name, timeout=cfg.stop_timeout)
        old_stopped = True
        _flush_logs(client, name, cfg)
        client.remove(name)
        client.rename(canary, name)
        return f"canary-swapped {name}"
    except Exception as exc:
        if not old_stopped:
            # Fail closed: the live container was never stopped, so only the
            # canary goes. Not when the create failed and it is unknown whether
            # a canary was there before: then this one may not be ours.
            if created or leftover is not None:
                vars(exc)["diagnostics"] = _canary_diagnostics(client, canary)
                _discard_canary(client, canary, cfg)
            raise
        if _finish_swap(client, canary, name):
            return f"canary-swapped {name} (after a retry: {type(exc).__name__})"
        return _rescue(spec, client, cfg, exc)


def _finish_swap(client: DockerClient, canary: str, name: str) -> bool:
    """Try the end of a swap again: remove the stopped ``name``, rename the canary.

    The canary is healthy and serves, so a second try costs nothing, and the
    rescue would stop it. True when ``name`` is the new container.
    """
    for _ in range(_FINISH_ATTEMPTS):
        time.sleep(_FINISH_WAIT)
        now = _inspect(client, canary)
        if now is None:
            continue  # unknown: the remove below could hit the new container
        if not now.exists:
            # The rename worked although the call raised, or the canary is gone.
            live = _inspect(client, name)
            return live is not None and live.running
        try:
            client.remove(name)
            client.rename(canary, name)
            return True
        except Exception:  # noqa: BLE001 - tried again, then the rescue reports it
            continue
    return False


def _rescue(
    spec: ContainerSpec, client: DockerClient, cfg: ReconcilerConfig, cause: Exception
) -> str:
    """Last step of a broken swap: give up the canary and create ``spec.name`` again.

    The old container is stopped or gone, and the canary cannot take its name.
    Stops the live canary gracefully first. When this fails too, nothing may
    serve, so the error says which containers are left.
    """
    name, canary = spec.name, f"{spec.name}{cfg.canary_suffix}"
    try:
        _stop_then_remove(client, canary, cfg)
        _stop_then_remove(client, name, cfg)
        client.create(spec)
    except Exception as exc:
        left = ", ".join(f"{n} is {_state_word(_inspect(client, n))}" for n in (name, canary))
        raise _SwapRescueFailed(
            f"the swap of {name} failed after the old container was stopped "
            f"({type(cause).__name__}: {cause}), and the rescue failed too "
            f"({type(exc).__name__}: {exc}); now {left}"
        ) from exc
    return f"recreated {name} (canary fallback: {type(cause).__name__})"


def _state_word(state: ContainerState | None) -> str:
    if state is None:
        return "unknown"
    return (state.status or "present") if state.exists else "absent"


def _wait_healthy(client: DockerClient, name: str, cfg: ReconcilerConfig) -> bool:
    """Poll until the canary is healthy.

    Fails fast on an exited/dead container or crash loop (restart_count > 0).
    A transient 'unhealthy'/'starting' is tolerated — we keep polling rather
    than fail on a single bad read (Docker 29 reports a brief unhealthy right
    after start).

    A container with no healthcheck passes once every poll saw it ``running``
    for ``canary_settle_seconds``. One look proves only that the process was
    started: a bad setting often ends it a second or two later. This wait has
    its own length and does not end at ``healthcheck_timeout``.
    """
    poll = max(cfg.healthcheck_poll, 0.001)
    attempts = max(1, int(cfg.healthcheck_timeout / poll))
    settle_polls = math.ceil(max(cfg.canary_settle_seconds, 0.0) / poll)
    reads = 0
    settled = 0
    while True:
        state = client.inspect(name)
        reads += 1
        if not state.exists or state.status in ("exited", "dead"):
            return False
        if state.restart_count > 0:
            return False
        if state.health == "healthy":
            return True
        if state.health is None and state.running:
            if settled >= settle_polls:
                return True
            settled += 1
        else:
            settled = 0
            if reads >= attempts:
                return False
        time.sleep(poll)
