"""Typed domain model for the server-side reconciler.

Pure data — no docker SDK, no I/O. The functional core (:mod:`planner`) consumes
these types; the imperative shell (:mod:`docker_client`, executor) turns them
into docker calls.
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

ContainerType = Literal["service", "accessory", "infra"]

#: The one-shot ``release`` container of a spec is ``<name>-release`` and
#: carries this label with ``<name>`` as its value (never the managed label,
#: so orphan removal and the receipt never see it).
RELEASE_SUFFIX = "-release"
RELEASE_LABEL = "com.bay.release-of"

#: The names a pass uses beside ``<name>`` while it replaces a container: the
#: canary of a swap, and the old container of a recreate until the new one
#: runs. A leftover of either belongs to ``<name>``: the executor clears it,
#: and the planner never lists it as an orphan.
CANARY_SUFFIX = "-new"
ROLLBACK_SUFFIX = "-bay-rollback"


def release_command_kwargs(release: str | Sequence[str] | None) -> dict[str, object]:
    """The ``entrypoint`` and ``command`` of a release one-shot.

    A string runs as ``/bin/sh -c <release>`` with the image ENTRYPOINT
    overridden, so an exec-form ``ENTRYPOINT ["node"]`` does not turn it into
    ``node sh -c ...``. A list keeps the image ENTRYPOINT and is its arguments.
    """
    if isinstance(release, str):
        return {"entrypoint": ["/bin/sh"], "command": ["-c", release]}
    return {"command": [str(a) for a in release or ()]}

_DURATION_UNITS_NS: dict[str, int] = {
    "ns": 1,
    "us": 1_000,
    "µs": 1_000,
    "ms": 1_000_000,
    "s": 1_000_000_000,
    "m": 60_000_000_000,
    "h": 3_600_000_000_000,
}

_DURATION_PART_RE = re.compile(r"(\d+(?:\.\d+)?)(ns|us|µs|ms|s|m|h)")

_DURATION_KEYS = ("interval", "timeout", "start_period")


def duration_ns(value: object) -> int:
    """A Go duration string or a number of nanoseconds -> integer nanoseconds.

    The docker SDK's ``Healthcheck`` wants ``interval``, ``timeout`` and
    ``start_period`` as integer nanoseconds. A services.yml healthcheck writes
    them in compose syntax (``5s``), and the daemon rejects a string with
    "cannot unmarshal string into Go struct field
    HealthcheckConfig.Config.Healthcheck.Interval of type time.Duration".
    Numbers pass through as int, so a spec that already carries nanoseconds is
    converted a second time without changing.
    """
    if isinstance(value, bool):
        raise ValueError(f"not a duration: {value!r}")
    if isinstance(value, int | float):
        return int(value)
    text = str(value).strip()
    if not text:
        raise ValueError("not a duration: empty string")
    sign = 1
    if text[0] in "+-":
        sign = -1 if text[0] == "-" else 1
        text = text[1:]
    total = 0.0
    position = 0
    for match in _DURATION_PART_RE.finditer(text):
        if match.start() != position:
            break
        total += float(match.group(1)) * _DURATION_UNITS_NS[match.group(2)]
        position = match.end()
    if position != len(text) or not position:
        raise ValueError(f"not a duration: {value!r}")
    return sign * int(total)


def healthcheck_to_sdk(hc: Mapping[str, object]) -> dict[str, Any]:
    """A healthcheck block -> the docker SDK ``healthcheck`` argument.

    Where this runs is the whole point. The reconciler calls it from
    ``bundle.spec_from_dict``, while the JSON bundle is being turned into
    ContainerSpecs, which is before the fleet is observed and before a single
    action is planned. That is the only place a rejected duration is free. By
    the time ``SdkDockerClient.create`` runs, a Recreate has already removed
    the running container, so raising there costs the same outage the daemon's
    own 400 cost: on 2026-09-10 postgres was absent for about ten minutes and
    every service on that host that talks to it went down. A bad duration must
    therefore stop the run before the first remove, not at the create.

    ``create`` still calls this, on a spec whose durations are already ints. It
    is a passthrough then, and it stays because a ContainerSpec built by hand
    rather than loaded from a bundle carries whatever its caller wrote, and
    ``healthcheck`` is typed ``Mapping[str, object]``, which guarantees
    nothing.

    Only the three duration fields are rewritten. ``test`` is handed over
    untouched and ``retries`` is coerced to int.
    """
    out: dict[str, Any] = dict(hc)
    for key in _DURATION_KEYS:
        if key in out and out[key] is not None:
            try:
                out[key] = duration_ns(out[key])
            except ValueError as exc:
                raise ValueError(f"healthcheck {key}: {exc}") from exc
    if "retries" in out and out["retries"] is not None:
        out["retries"] = int(out["retries"])
    return out


def tmpfs_to_sdk(entries: Sequence[str]) -> dict[str, str]:
    """``("/run/x", "/tmp:size=1m")`` -> ``{"/run/x": "", "/tmp": "size=1m"}`` (docker SDK form)."""
    out: dict[str, str] = {}
    for entry in entries:
        path, _, options = entry.partition(":")
        out[path] = options
    return out


@dataclass(frozen=True)
class ContainerSpec:
    """Desired state of one container, fully resolved on the CLI side.

    ``config_hash`` is precomputed at bundle time (where vault is already
    decrypted) so the reconciler compares opaque strings and never touches
    secrets. For build services the hash must incorporate the resolved image
    digest, so a rebuilt image under a constant tag still busts the gate.
    """

    name: str
    image: str
    type: ContainerType
    config_hash: str
    env: Mapping[str, str] = field(default_factory=dict)
    volumes: Sequence[str] = ()
    networks: Sequence[str] = ()
    network_mode: str | None = None
    ports: Sequence[str] = ()
    command: str | Sequence[str] | None = None
    entrypoint: str | Sequence[str] | None = None
    user: str | None = None  # "<uid>:<gid>" — see the webhook receiver spec
    restart_policy: str = "unless-stopped"
    mem_limit: str | None = None
    memswap_limit: str | None = None
    #: CPU limit in billionths of a core (docker ``NanoCpus``), from bay.toml
    #: ``cpus`` times 1e9. None means no limit. The hash covers it because
    #: ``bay_spec_hash`` reads the raw spec, where the key exists only when
    #: ``cpus`` is set.
    nano_cpus: int | None = None
    #: Size of /dev/shm in bytes (docker ``HostConfig.ShmSize``), from bay.toml
    #: ``shm_size``. None means docker's default (64 MiB). The hash covers it
    #: because ``bay_spec_hash`` reads the raw spec, where the key exists only
    #: when ``shm_size`` is set, so a container without it keeps its hash.
    shm_size: int | None = None
    #: Resolver addresses for this container only (docker ``--dns``,
    #: HostConfig.Dns), in order. Empty means docker's default. The hash covers
    #: it because ``bay_spec_hash`` reads the raw spec, where the key exists
    #: only when ``dns`` is set.
    dns: Sequence[str] = ()
    #: Fixed IPv4 addresses per network (``{network: address}``), only for an
    #: egress container (bay.toml ``egress``), which sits at ``.2`` of its own
    #: network so the firewall can name it. Empty means docker picks.
    network_ips: Mapping[str, str] = field(default_factory=dict)
    #: Linux capabilities to drop (docker ``--cap-drop``) and security options
    #: (docker ``--security-opt``). Bay sets them on an egress container
    #: (``NET_RAW`` and ``no-new-privileges:true``) and on headscale (``ALL``).
    #: Empty means docker's default.
    cap_drop: Sequence[str] = ()
    security_opt: Sequence[str] = ()
    #: Capabilities to add back after ``cap_drop`` (docker ``--cap-add``).
    #: Headscale keeps ``DAC_OVERRIDE`` only. Empty means none.
    cap_add: Sequence[str] = ()
    #: Read-only root filesystem (docker ``--read-only``). Volumes and tmpfs
    #: mounts stay writable.
    read_only: bool = False
    #: tmpfs mounts, ``"<path>"`` or ``"<path>:<options>"`` (docker
    #: ``--tmpfs``). Empty means none.
    tmpfs: Sequence[str] = ()
    labels: Mapping[str, str] = field(default_factory=dict)
    healthcheck: Mapping[str, object] | None = None
    log_driver: str | None = None
    log_options: Mapping[str, str] | None = None
    zero_downtime: bool = False
    build: bool = False
    #: ``bay.toml`` ``release``: a command run once in a one-shot container of
    #: the new image before this container is created or recreated. A string
    #: runs as ``/bin/sh -c <release>`` with the image ENTRYPOINT overridden. A
    #: tuple of strings keeps the image ENTRYPOINT and is its arguments. A
    #: non-zero exit or a timeout fails the action before the old container is
    #: touched. Not hashed: a changed command alone recreates
    #: nothing.
    release: str | tuple[str, ...] | None = None
    #: Only in a check-mode plan, and only when the env file the deploy would
    #: write differs from the one on the box: ``{"live", "added", "removed",
    #: "changed", "reordered"}``. KEY NAMES and booleans only, never a value.
    #: ``live`` is false when the box has no env file yet. Not hashed: the
    #: config hash already folds in the env file bytes. The planner turns it
    #: into the ``env_file`` reason.
    env_file_change: Mapping[str, object] | None = None

    @property
    def wires_networks(self) -> bool:
        """True when the container needs more than docker's one-network create.

        That is a second network or a fixed address: today only an egress
        container (one network, a fixed ``.2``) and its clients (``services``
        plus the egress network). Only these specs take the create, connect,
        start path, and only these recreate when their network attachments
        drift. Every other spec is created and planned exactly as before.
        """
        return not self.network_mode and (len(self.networks) > 1 or bool(self.network_ips))


@dataclass(frozen=True)
class ContainerState:
    """Observed state of one container, parsed from a single docker list call."""

    name: str
    exists: bool
    image: str | None = None  # the image REFERENCE, e.g. "bay-webhook:latest"
    config_hash: str | None = None
    status: str | None = None  # running | exited | created | ...
    health: str | None = None  # healthy | unhealthy | starting | None
    managed: bool = False  # carries the "managed" label (either spelling)
    restart_count: int = 0
    port_bindings: tuple[str, ...] = ()  # normalized '<ip>:<host_port>', sorted
    # The image id the RUNNING container was created from (docker's top-level
    # ``.Image``), and the id that same reference resolves to on the host RIGHT
    # NOW. They diverge when the tag is floating and the image was rebuilt or
    # re-pulled underneath a container that is still running the old layers.
    image_id: str | None = None
    local_image_id: str | None = None
    # What the container runs with now, read from the same list call. Only the
    # plan-only report reads these, to name WHY a container recreates; the
    # decision itself stays on the config hash. ``env`` holds values (secrets
    # included), so it is never printed: the report names keys only. None
    # means docker did not report the field. Excluded from repr, eq and hash.
    env: Mapping[str, str] | None = field(default=None, repr=False, compare=False, hash=False)
    labels: Mapping[str, str] = field(
        default_factory=dict, repr=False, compare=False, hash=False
    )
    volumes: tuple[str, ...] | None = field(default=None, compare=False, hash=False)
    # The memory cap and the memory-plus-swap cap in bytes, from docker's
    # ``HostConfig.Memory`` and ``HostConfig.MemorySwap``. 0 is "no cap" and -1
    # on swap is "unlimited swap". None means docker did not report the field.
    memory: int | None = field(default=None, compare=False, hash=False)
    memory_swap: int | None = field(default=None, compare=False, hash=False)
    # The CPU cap in billionths of a core, from docker's ``HostConfig.NanoCpus``.
    # 0 is "no cap". None means docker did not report the field.
    nano_cpus: int | None = field(default=None, compare=False, hash=False)
    # The /dev/shm size in bytes, from docker's ``HostConfig.ShmSize``. Docker
    # reports 67108864 (64 MiB) when none was given. None means docker did not
    # report the field.
    shm_size: int | None = field(default=None, compare=False, hash=False)
    # The resolvers the running container was created with, from docker's
    # ``HostConfig.Dns``, in order. () is "none set". None means docker did not
    # report the field.
    dns: tuple[str, ...] | None = field(default=None, compare=False, hash=False)
    # The networks the container is attached to, from docker's
    # ``NetworkSettings.Networks``: name -> the fixed IPv4 address it was given
    # (``IPAMConfig.IPv4Address``), "" when docker picked the address. None
    # means docker did not report the field.
    networks: Mapping[str, str] | None = field(default=None, compare=False, hash=False)
    # The ``bay.stack`` label: which stack created the container. None when the
    # label is missing (a pre-1.0 container). Read only by orphan removal.
    stack: str | None = field(default=None, compare=False, hash=False)

    @property
    def running(self) -> bool:
        return self.status == "running"

    @property
    def image_drifted(self) -> bool:
        """True when the local image for this reference is not the running one.

        Unknown is not drift. A never-pulled image (``local_image_id`` None) or
        a container docker reported without an id yields False, so a missing
        image can never force a redeploy on its own.
        """
        if not self.image_id or not self.local_image_id:
            return False
        return self.image_id != self.local_image_id


# ── Actions (discriminated union) ──────────────────────────────────────────


@dataclass(frozen=True)
class NoOp:
    """Container already matches desired state — nothing to do."""

    name: str


@dataclass(frozen=True)
class Create:
    """Container does not exist yet — create it."""

    spec: ContainerSpec


@dataclass(frozen=True)
class Recreate:
    """Container exists but drifted — stop/replace in place (brief downtime)."""

    spec: ContainerSpec
    reason: str


@dataclass(frozen=True)
class CanarySwap:
    """Container drifted — zero-downtime swap via a -new canary."""

    spec: ContainerSpec
    reason: str


@dataclass(frozen=True)
class Remove:
    """Managed container no longer desired — remove it."""

    name: str
    reason: str


Action = NoOp | Create | Recreate | CanarySwap | Remove


@dataclass(frozen=True)
class Plan:
    """The ordered set of actions to converge observed -> desired."""

    actions: tuple[Action, ...] = ()

    @property
    def changes(self) -> tuple[Action, ...]:
        """Actions that actually mutate state (everything but NoOp)."""
        return tuple(a for a in self.actions if not isinstance(a, NoOp))

    @property
    def is_noop(self) -> bool:
        return len(self.changes) == 0

    def summary(self) -> dict[str, int]:
        """Count of actions by kind, for the observability report."""
        out: dict[str, int] = {}
        for action in self.actions:
            kind = type(action).__name__
            out[kind] = out.get(kind, 0) + 1
        return out


def action_target(action: Action) -> str:
    """The container name an action operates on."""
    if isinstance(action, (Create, Recreate, CanarySwap)):
        return action.spec.name
    return action.name


ActionStatus = Literal["done", "skipped", "failed"]


@dataclass(frozen=True)
class ActionResult:
    """Outcome of one applied action.

    Observability contract: every action terminates in a recorded,
    operator-visible status — a failure is captured here, never swallowed.
    """

    action: Action
    status: ActionStatus
    detail: str = ""
    #: Only for a failed canary: what the canary looked like before it was
    #: removed (``executor._canary_diagnostics`` lists the keys). ``log_tail``
    #: is NOT scrubbed, so this never goes into :meth:`ExecutionReport.to_dict`,
    #: the receipt or a log line. bayd scrubs it into a forensic bundle.
    diagnostics: Mapping[str, object] | None = field(
        default=None, repr=False, compare=False, hash=False
    )


@dataclass(frozen=True)
class ExecutionReport:
    """The result of executing a Plan — serialized to JSON for the operator."""

    results: tuple[ActionResult, ...] = ()

    @property
    def failed(self) -> tuple[ActionResult, ...]:
        return tuple(r for r in self.results if r.status == "failed")

    @property
    def ok(self) -> bool:
        return len(self.failed) == 0

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "changed": any(r.status == "done" for r in self.results),
            "results": [
                {
                    "kind": type(r.action).__name__,
                    "name": action_target(r.action),
                    "status": r.status,
                    "detail": r.detail,
                }
                for r in self.results
            ],
        }


@dataclass(frozen=True)
class ReconcilerConfig:
    """Tunables for the execute shell — mirror the container_lifecycle defaults."""

    canary_suffix: str = CANARY_SUFFIX
    healthcheck_timeout: float = 120.0
    # 1s, not 5s: the timeout is the safety budget, the poll is only the
    # granularity of noticing. A canary that goes healthy at t=0.3s used to be
    # waited on for a full 5s per swap. The attempt count rises to match; the
    # worst case is unchanged.
    healthcheck_poll: float = 1.0
    #: Seconds a canary with no Docker healthcheck must stay ``running``, with
    #: no restart, before it replaces the old container. ``health`` in bay.toml
    #: is a Traefik check, not a Docker one, so this is the only gate most
    #: services have. Local to the box: it is not part of a signed manifest.
    canary_settle_seconds: float = 10.0
    stop_timeout: int = 30
    #: Seconds a ``release`` one-shot may run (``bay_release_timeout``).
    release_timeout: float = 600.0
    #: False: never run ``release``. Only the rollback of a webhook build sets it
    #: (``bay_reconcile.swap --skip-release``): it starts the previous image, and
    #: the release of that image must not run against a database that the newer
    #: release already changed. Not a bundle or manifest key.
    run_release: bool = True
    #: Containers whose log archive is flushed before the executor removes them
    #: (bay.toml ``logs``). Empty means no flush.
    log_flush: frozenset[str] = frozenset()
    #: The archiver unit (``log_archive_unit_name``) and the seconds a flush may
    #: take (``log_archive_flush_timeout``).
    log_flush_unit: str = "bay-logarchive"
    log_flush_timeout: float = 30.0
    #: The systemctl path the sudoers rule names (``log_archive_systemctl_path``).
    log_flush_systemctl: str = "/usr/bin/systemctl"
