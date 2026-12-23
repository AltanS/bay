"""Pure planning core: desired + observed -> Plan.

No I/O, no docker SDK — deterministic and fully unit-testable. This is the
server-side analogue of the Ansible ``container_lifecycle`` decision logic and
is pinned by the same parity-oracle assertions (S3).
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

from .models import (
    CANARY_SUFFIX,
    ROLLBACK_SUFFIX,
    Action,
    CanarySwap,
    ContainerSpec,
    ContainerState,
    Create,
    NoOp,
    Plan,
    Recreate,
    Remove,
    action_target,
)
from .observe import desired_port_tuples, volume_tuples

#: Docker's status of a container that ``docker create`` made and nothing started.
_NEVER_STARTED = "created"


def canary_blocker(spec: ContainerSpec) -> str | None:
    """What a second copy of ``spec`` cannot share with the live one, or None."""
    if spec.ports:
        return "published ports"
    if spec.network_mode == "host":
        return "host network"
    if spec.network_ips:
        return "fixed address"
    return None


def canary_allowed(spec: ContainerSpec) -> bool:
    """Whether a new copy of ``spec`` may run beside the live one until it is healthy.

    The one rule for a full pass (:func:`plan`) and for a single swap
    (:mod:`bay_reconcile.swap`). A host port, the host network and a fixed
    address belong to one container at a time: a canary that wants the same
    one never starts, so such a service gets a plain recreate and a short stop.
    An accessory never runs twice, because both copies would write one volume.
    """
    return spec.zero_downtime and spec.type == "service" and canary_blocker(spec) is None


def plan(
    desired: Sequence[ContainerSpec],
    observed: Mapping[str, ContainerState],
    *,
    remove_orphans: bool = False,
    stack: str | None = None,
) -> Plan:
    """Compute the reconcile plan from desired specs and observed state.

    Decision table (mirrors the S1 config-hash gate, fleet-wide):

    - container missing            -> Create
    - config_hash matches AND the image id matches -> NoOp
    - the same, but the container never started (docker status ``created``)
      -> Recreate. ``exited`` stays a NoOp: that container ran, and someone or
      its own end stopped it.
    - config_hash differs/absent    -> CanarySwap (:func:`canary_allowed`) else Recreate
    - image id differs from the local one -> same change path as a config change
    - managed container not desired -> Remove (orphan cleanup)
    - hash and image match, but a spec that wires networks (a second network
      or a fixed address, ``ContainerSpec.wires_networks``) is not attached
      as it says -> same change path. A push build or a hand ``docker network
      disconnect`` can drop the egress network without touching the hash
      label. Every other spec ignores its networks here, as before.

    The image check is what the config hash alone cannot see. The hash covers
    the config TEXT, so a rebuilt image under an unchanged reference (the
    classic ``:latest``, but equally a pinned tag re-pulled after a fix) left
    the old container running and the run reported NoOp.

    ``stack`` limits orphan removal to one stack: a container whose
    ``bay.stack`` label names another stack is left alone. A container with no
    such label still counts as an orphan. None means no limit.

    Raises ValueError for a port that does not parse. That has to happen here,
    where nothing is changed yet: a create that fails on it comes after the
    old container was stopped.
    """
    actions: list[Action] = []
    desired_names = {spec.name for spec in desired}
    for spec in desired:
        try:
            desired_port_tuples(spec.ports)
        except ValueError as exc:
            raise ValueError(f"{spec.name!r}: {exc}") from exc

    for spec in desired:
        state = observed.get(spec.name)
        if state is None or not state.exists:
            actions.append(Create(spec))
        elif (
            state.config_hash
            and state.config_hash == spec.config_hash
            and not state.image_drifted
            and not (spec.wires_networks and _networks_reason(spec, state))
        ):
            if state.status == _NEVER_STARTED:
                # Nothing serves under this name, so a canary would protect nothing.
                actions.append(Recreate(spec, "the container was created but never started"))
            else:
                actions.append(NoOp(spec.name))
        else:
            reason = _change_reason(spec, state)
            blocker = _canary_blocker_now(spec, state, desired_names)
            if spec.zero_downtime and spec.type == "service" and blocker is None:
                actions.append(CanarySwap(spec, reason))
            else:
                if blocker and spec.zero_downtime and spec.type == "service":
                    reason += f" ({blocker} — canary unsafe, standard recreate)"
                actions.append(Recreate(spec, reason))

    # Orphan removal is opt-in: a bundle that doesn't enumerate every managed
    # container must never remove one (e.g. a partial/transitional desired set).
    if remove_orphans:
        # The helper containers of a replacement are not orphans. One can be
        # the only live copy, or belong to a webhook swap that runs right now.
        # The executor clears them once `<name>` runs again.
        helpers = {f"{spec.name}{ROLLBACK_SUFFIX}" for spec in desired} | {
            f"{spec.name}{CANARY_SUFFIX}" for spec in desired if spec.type == "service"
        }
        for name, state in observed.items():
            if not state.managed or name in desired_names or name in helpers:
                continue
            if stack is not None and state.stack is not None and state.stack != stack:
                continue
            actions.append(Remove(name, "orphaned — not in desired set"))

    return Plan(tuple(actions))


def _canary_blocker_now(
    spec: ContainerSpec, state: ContainerState, desired_names: set[str]
) -> str | None:
    """:func:`canary_blocker`, plus what only the box and the other specs can tell."""
    if desired_port_tuples(spec.ports) != state.port_bindings:
        return "port drift"
    if f"{spec.name}{CANARY_SUFFIX}" in desired_names:
        return f"{spec.name}{CANARY_SUFFIX} is another container"
    return canary_blocker(spec)


#: Reason codes in :func:`describe`. Each reason is ``"<code>: <detail>"``; the
#: CLI reads the code (``bay plan --remote``), a person reads the detail.
REASON_CODES = (
    "missing",
    "orphan",
    "config_hash",
    "image",
    "env",
    "env_file",
    "labels",
    "ports",
    "volumes",
    "memory",
    "cpus",
    "shm_size",
    "dns",
    "networks",
    "stopped",
)

_ACTION_WORD = {
    NoOp: "noop",
    Create: "create",
    Recreate: "recreate",
    CanarySwap: "recreate",
    Remove: "remove",
}

_MAX_KEYS = 8


def describe(
    the_plan: Plan,
    desired: Sequence[ContainerSpec],
    observed: Mapping[str, ContainerState],
) -> list[dict[str, object]]:
    """One entry per container of the plan: ``{name, action, reasons}``.

    ``action`` is ``noop``, ``create``, ``recreate`` (a canary swap counts as
    one), ``start`` or ``remove``. The planner never emits ``start`` today: a
    stopped container whose hash matches is a NoOp and stays stopped, which the
    ``stopped`` reason says.

    The decision is the planner's (the config hash and the image id). The
    reasons go further and say what differs, from what docker reports for the
    running container: the image reference, env values (KEY NAMES only, never a
    value), labels, ports, volumes and the memory caps (``memory``). When the
    hash changed and none of those differ, the reason is ``config_hash`` alone.
    The hash folds in the env FILE bytes and other settings (command,
    healthcheck, networks, log options) that docker inspect does not report.

    The env file is the one cause that can be named: in a check-mode plan the
    deploy renders every env file into a scratch directory on the box and
    compares it with the live file (``roles/container_lifecycle/tasks/
    reconcile.yml``). A difference arrives as ``spec.env_file_change`` and
    becomes the ``env_file`` reason, with "same variables, different order"
    when only the line order moved.
    """
    by_name = {spec.name: spec for spec in desired}
    out: list[dict[str, object]] = []
    for action in the_plan.actions:
        name = action_target(action)
        state = observed.get(name)
        reasons: list[str] = []
        if isinstance(action, Create):
            reasons.append("missing: no container with this name on the box")
        elif isinstance(action, Remove):
            reasons.append("orphan: a managed container that the deploy no longer lists")
        elif isinstance(action, NoOp):
            if state is not None and state.status and not state.running:
                reasons.append(
                    f"stopped: the container is {state.status}; the deploy leaves it as it is"
                )
        else:
            assert state is not None
            spec = by_name[name]
            reasons = _diff_reasons(spec, state)
            if isinstance(action, CanarySwap):
                reasons.append("zero_downtime: a canary takes over before the old one stops")
            elif spec.zero_downtime and spec.type == "service" and (why := canary_blocker(spec)):
                reasons.append(f"zero_downtime: a short stop, no canary is possible ({why})")
        out.append({"name": name, "action": _ACTION_WORD[type(action)], "reasons": reasons})
    return out


def _keys(keys: Sequence[str]) -> str:
    shown = ", ".join(keys[:_MAX_KEYS])
    more = len(keys) - _MAX_KEYS
    return shown + (f" and {more} more" if more > 0 else "")


def _diff_reasons(spec: ContainerSpec, state: ContainerState) -> list[str]:
    reasons: list[str] = []
    hash_changed = state.config_hash != spec.config_hash
    detail: list[str] = []
    if state.status == _NEVER_STARTED:
        detail.append("stopped: the container was created but never started")
    if state.image and state.image != spec.image:
        detail.append(f"image: reference changed ({state.image} -> {spec.image})")
    if state.image_drifted:
        detail.append(f"image: {_image_reason(state)}")
    if state.env is not None:
        changed = sorted(k for k, v in spec.env.items() if state.env.get(k) != str(v))
        if changed:
            detail.append(f"env: values differ for {_keys(changed)}")
    labels = sorted(k for k, v in spec.labels.items() if state.labels.get(k) != str(v))
    if labels:
        detail.append(f"labels: differ for {_keys(labels)}")
    if desired_port_tuples(spec.ports) != state.port_bindings:
        detail.append(
            "ports: the published ports differ"
            + (" (a canary is unsafe, so a plain recreate)" if spec.zero_downtime else "")
        )
    if state.volumes is not None and volume_tuples(spec.volumes) != volume_tuples(state.volumes):
        detail.append("volumes: the mounts differ")
    memory = _memory_reason(spec, state)
    if memory:
        detail.append(memory)
    cpus = _cpus_reason(spec, state)
    if cpus:
        detail.append(cpus)
    shm = _shm_size_reason(spec, state)
    if shm:
        detail.append(shm)
    dns = _dns_reason(spec, state)
    if dns:
        detail.append(dns)
    networks = _networks_reason(spec, state)
    if networks:
        detail.append(networks)
    env_file = env_file_reason(spec.env_file_change)
    if env_file:
        detail.append(env_file)
    if not state.config_hash:
        reasons.append("config_hash: the container has no config-hash label")
    elif hash_changed:
        text = f"config_hash: changed ({state.config_hash[:12]} -> {spec.config_hash[:12]})"
        if not detail:
            text += (
                "; image, env, labels, ports, volumes, memory, cpus and shm_size match, "
                "and the cause (the env file bytes, command, healthcheck or another hashed "
                "setting) is not readable from docker inspect"
            )
        reasons.append(text)
    reasons.extend(detail)
    return reasons


def _names(value: object) -> list[str]:
    return sorted(str(v) for v in value) if isinstance(value, list | tuple) else []


def env_file_reason(change: Mapping[str, object] | None) -> str | None:
    """``env_file: <detail>`` from a check-mode env file comparison, or None.

    Names keys only. ``reordered`` with nothing added, removed or changed is
    the case a key-set check alone cannot explain: the same variables with the
    same values, written in another order. The bytes differ, so the config
    hash differs, so the deploy recreates the container.
    """
    if not change:
        return None
    if not change.get("live", True):
        return "env_file: the box has no env file for it yet"
    added, removed, changed = (_names(change.get(k)) for k in ("added", "removed", "changed"))
    parts: list[str] = []
    if added:
        parts.append(f"new variables {_keys(added)}")
    if removed:
        parts.append(f"variables removed: {_keys(removed)}")
    if changed:
        parts.append(f"values differ for {_keys(changed)}")
    if not parts:
        parts.append(
            "same variables, different order"
            if change.get("reordered")
            else "same variables and values; only comments or blank lines differ"
        )
    return "env_file: the env file bytes differ (" + "; ".join(parts) + ")"


_SIZE = re.compile(r"^(\d+)([bkmg]?)b?$", re.IGNORECASE)
_UNITS = {"": 1, "b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}


def _bytes(value: str | None) -> int | None:
    """Bytes in a docker size string (``512m``); 0 for unset; None when unreadable."""
    if value is None or value == "":
        return 0
    match = _SIZE.match(str(value).strip())
    if match is None:
        return None
    return int(match.group(1)) * _UNITS[match.group(2).lower()]


def _fmt_bytes(n: int) -> str:
    if n < 0:
        return "unlimited"
    if n == 0:
        return "none"
    for unit, size in (("g", 1024**3), ("m", 1024**2), ("k", 1024)):
        if n % size == 0:
            return f"{n // size}{unit}"
    return f"{n}b"


def _memory_reason(spec: ContainerSpec, state: ContainerState) -> str | None:
    """Name a difference in the memory cap or the memory-plus-swap cap.

    The running container reports both in bytes. A spec with no memswap_limit
    leaves swap to docker, which sets the swap cap to twice the memory cap
    (0 when there is no memory cap), so those two values count as a match.
    """
    want_mem, want_swap = _bytes(spec.mem_limit), _bytes(spec.memswap_limit)
    if want_mem is None or want_swap is None:
        return None
    parts: list[str] = []
    if state.memory is not None and state.memory != want_mem:
        parts.append(f"mem_limit {_fmt_bytes(state.memory)} -> {_fmt_bytes(want_mem)}")
    if state.memory_swap is not None:
        if spec.memswap_limit:
            swap_ok = state.memory_swap == want_swap
        else:
            swap_ok = state.memory_swap in (0, 2 * (state.memory or 0))
        if not swap_ok:
            now = _fmt_bytes(state.memory_swap)
            then = _fmt_bytes(want_swap) if spec.memswap_limit else "docker's default"
            parts.append(f"memswap_limit {now} -> {then}")
    if not parts:
        return None
    return "memory: " + ", ".join(parts)


def _fmt_cpus(nano: int) -> str:
    return f"{nano / 1e9:g}"


def _cpus_reason(spec: ContainerSpec, state: ContainerState) -> str | None:
    """Name a difference in the CPU cap (``cpus: 0 -> 2``, ``cpus: 2 -> 1.5``).

    The running container reports ``HostConfig.NanoCpus``; 0 is "no cap". A spec
    with no ``cpus`` wants 0, so a container with no cap is no difference.
    """
    if state.nano_cpus is None:
        return None
    want = spec.nano_cpus or 0
    if state.nano_cpus == want:
        return None
    return f"cpus: {_fmt_cpus(state.nano_cpus)} -> {_fmt_cpus(want)}"


#: What docker gives /dev/shm when no size was asked for.
_DEFAULT_SHM = 64 * 1024**2


def _shm_size_reason(spec: ContainerSpec, state: ContainerState) -> str | None:
    """Name a difference in the /dev/shm size (``shm_size: 64m -> 256m``).

    The running container reports ``HostConfig.ShmSize`` in bytes: 67108864
    (64 MiB) when no size was given, 0 on some old containers. A spec with no
    ``shm_size`` wants docker's default, so both of those are no difference and
    no existing container is named for this.
    """
    if state.shm_size is None:
        return None
    want = spec.shm_size or _DEFAULT_SHM
    now = state.shm_size or _DEFAULT_SHM
    if now == want:
        return None
    return f"shm_size: {_fmt_bytes(now)} -> {_fmt_bytes(want)}"


def _dns_reason(spec: ContainerSpec, state: ContainerState) -> str | None:
    """Name a difference in the container's resolver list (order counts)."""
    if state.dns is None:
        return None
    want = tuple(spec.dns)
    if state.dns == want:
        return None
    now = ", ".join(state.dns) or "docker's default"
    then = ", ".join(want) or "docker's default"
    return f"dns: {now} -> {then}"


def _networks_reason(spec: ContainerSpec, state: ContainerState) -> str | None:
    """Name a difference in the networks the container is attached to.

    Only for a container on user networks (not ``network_mode``), and only
    when docker reported its networks. A fixed address (``network_ips``) must
    match too; a network without one may have any address.
    """
    if spec.network_mode or not spec.networks or state.networks is None:
        return None
    want, have = set(spec.networks), set(state.networks)
    parts: list[str] = []
    if want - have:
        parts.append("not attached to " + ", ".join(sorted(want - have)))
    if have - want:
        parts.append("also attached to " + ", ".join(sorted(have - want)))
    for net, address in sorted(spec.network_ips.items()):
        now = state.networks.get(net)
        if now is not None and now != address:
            parts.append(f"address on {net} {now or 'picked by docker'} -> {address}")
    if not parts:
        return None
    return "networks: " + "; ".join(parts)


def _change_reason(spec: ContainerSpec, state: ContainerState) -> str:
    if not state.config_hash:
        return "no config-hash label (pre-reconciler container)"
    if state.config_hash == spec.config_hash:
        if not state.image_drifted:
            # The only other way past the NoOp gate: a wired spec's networks.
            return _networks_reason(spec, state) or "networks: drift"
        return _image_reason(state)
    reason = f"config-hash changed ({state.config_hash[:12]} -> {spec.config_hash[:12]})"
    if state.image_drifted:
        reason += f"; {_image_reason(state)}"
    return reason


def _image_reason(state: ContainerState) -> str:
    running = _short_id(state.image_id)
    local = _short_id(state.local_image_id)
    return f"image changed under {state.image or 'its reference'} ({running} -> {local})"


def _short_id(image_id: str | None) -> str:
    """'sha256:abcdef...' -> 'abcdef012345'; a bare id is shortened the same way."""
    if not image_id:
        return "unknown"
    return image_id.split(":", 1)[-1][:12]
