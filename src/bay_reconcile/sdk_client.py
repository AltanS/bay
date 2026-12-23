"""SDK-backed DockerClient: the only module that imports ``docker``.

Runs on the target host and turns a ContainerSpec into docker API calls. The
executor's logic is unit-tested against a FakeDockerClient; this thin adapter
is validated end-to-end on sandbox (S7). Image pulls are present-aware so a
no-op never contacts the registry.
"""
from __future__ import annotations

import threading
from collections.abc import Sequence
from typing import Any

import docker

from .logflush import flush_unit
from .models import (
    RELEASE_LABEL,
    RELEASE_SUFFIX,
    ContainerSpec,
    ContainerState,
    healthcheck_to_sdk,
    release_command_kwargs,
    tmpfs_to_sdk,
)
from .observe import (
    HASH_LABEL as _HASH_LABEL,
)
from .observe import (
    MANAGED_LABEL,
    STACK_LABEL,
    parse_port_specs,
    parse_state,
)

#: Container states in which nothing runs, so a leftover release container is safe to remove.
#: ``removing`` is Docker already deleting it; the remove call below tolerates it being gone.
_FINISHED = frozenset({"created", "exited", "dead", "removing"})


def _ports_to_sdk(ports: Sequence[str]) -> dict[str, object]:
    """'[<ip>:]<host>:<ctr>[/proto]' entries -> docker SDK ``ports`` mapping.

    The key keeps an explicit protocol (``3478/udp``) and is ``/tcp`` without
    one. A container port with several bindings maps to a list; with one, to
    the plain value. Raises ValueError for an entry that does not parse.
    """
    bindings: dict[str, list[object]] = {}
    for port in parse_port_specs(ports):
        binding = (port.host_ip, port.host_port) if port.host_ip else port.host_port
        bindings.setdefault(port.container_port, []).append(binding)
    return {key: found[0] if len(found) == 1 else found for key, found in bindings.items()}


class SdkDockerClient:
    """Concrete DockerClient backed by ``docker.from_env()``.

    When no explicit ``client`` is injected, each thread lazily receives its
    own ``docker.DockerClient`` via ``threading.local()``, so concurrent
    ``ThreadPoolExecutor`` workers never share a ``requests.Session`` or
    connection pool.
    """

    def __init__(
        self,
        *,
        managed_label: str = MANAGED_LABEL,
        stack_label: str = STACK_LABEL,
        stack: str = "bay",
        client: Any | None = None,
    ) -> None:
        self._explicit_client: Any | None = client
        self._local = threading.local()
        self._managed_label = managed_label
        self._stack_label = stack_label
        self._stack = stack

    @property
    def _c(self) -> Any:
        explicit = getattr(self, "_explicit_client", None)
        if explicit is not None:
            return explicit
        local: threading.local | None = getattr(self, "_local", None)
        if local is None:
            local = threading.local()
            self._local = local
        client = getattr(local, "client", None)
        if client is None:
            client = docker.from_env()
            local.client = client
        return client

    @_c.setter
    def _c(self, value: Any) -> None:
        self._explicit_client = value

    def observe(self, managed_label: str) -> dict[str, ContainerState]:
        out: dict[str, ContainerState] = {}
        local_ids: dict[str, str | None] = {}
        # The SDK inspects each listed container. A one-shot (a job, a release)
        # can end in between, and its NotFound must not stop the deploy. Only
        # that error is skipped: any other one would give a partial view, and
        # the planner would create what it does not see.
        for ctr in self._c.containers.list(all=True, ignore_removed=True):
            try:
                attrs = ctr.attrs
            except docker.errors.NotFound:
                continue
            reference = (attrs.get("Config") or {}).get("Image")
            state = parse_state(
                attrs,
                managed_label=managed_label,
                hash_label=_HASH_LABEL,
                local_image_id=self._local_image_id(reference, local_ids),
            )
            out[state.name] = state
        return out

    def _local_image_id(self, reference: object, cache: dict[str, str | None]) -> str | None:
        """The id ``reference`` resolves to in the LOCAL image store, or None.

        One lookup per distinct reference per observe pass, cached, because a
        fleet repeats the same image across containers. None means the daemon
        has no such image, which the planner reads as no evidence of change
        rather than as a reason to redeploy.
        """
        ref = str(reference or "").strip()
        if not ref:
            return None
        if ref not in cache:
            cache[ref] = self._image_id(ref)
        return cache[ref]

    def image_id(self, reference: str) -> str | None:
        """The local image id of ``reference``, or None (read by the receipt state)."""
        return self._image_id(reference)

    def image_tags(self, reference: str) -> list[str]:
        """The repo tags of the image ``reference`` names (an id works), or ``[]``.

        Read by the receipt state: a container with no commit label takes its
        commit from the image's single commit tag.
        """
        try:
            image = self._c.images.get(reference)
        except (docker.errors.ImageNotFound, docker.errors.APIError):
            return []
        return [str(t) for t in (getattr(image, "tags", None) or [])]

    def _image_id(self, reference: str) -> str | None:
        try:
            image = self._c.images.get(reference)
        except (docker.errors.ImageNotFound, docker.errors.APIError):
            # Never pulled, or the daemon could not answer. Both are "unknown".
            return None
        return str(getattr(image, "id", "") or "") or None

    def create(self, spec: ContainerSpec, *, name_override: str | None = None) -> None:
        labels = dict(spec.labels)
        labels[_HASH_LABEL] = spec.config_hash
        labels[self._managed_label] = "true"
        labels[self._stack_label] = self._stack
        kwargs: dict[str, Any] = {
            "name": name_override or spec.name,
            "image": spec.image,
            "detach": True,
            "restart_policy": {"Name": spec.restart_policy},
            "environment": dict(spec.env),
            "labels": labels,
        }
        if spec.network_mode:
            kwargs["network_mode"] = spec.network_mode
        elif spec.networks:
            kwargs["network"] = spec.networks[0]
        if spec.volumes:
            kwargs["volumes"] = list(spec.volumes)
        if spec.command is not None:
            kwargs["command"] = spec.command
        if spec.entrypoint is not None:
            kwargs["entrypoint"] = spec.entrypoint
        if spec.user:
            kwargs["user"] = spec.user
        if spec.mem_limit:
            kwargs["mem_limit"] = spec.mem_limit
        if spec.memswap_limit:
            kwargs["memswap_limit"] = spec.memswap_limit
        if spec.nano_cpus:
            kwargs["nano_cpus"] = spec.nano_cpus
        if spec.shm_size:
            kwargs["shm_size"] = spec.shm_size
        if spec.dns:
            kwargs["dns"] = list(spec.dns)
        if spec.cap_drop:
            kwargs["cap_drop"] = list(spec.cap_drop)
        if spec.security_opt:
            kwargs["security_opt"] = list(spec.security_opt)
        if spec.cap_add:
            kwargs["cap_add"] = list(spec.cap_add)
        if spec.read_only:
            kwargs["read_only"] = True
        if spec.tmpfs:
            kwargs["tmpfs"] = tmpfs_to_sdk(spec.tmpfs)
        if spec.ports:
            kwargs["ports"] = _ports_to_sdk(spec.ports)
        if spec.healthcheck:
            kwargs["healthcheck"] = healthcheck_to_sdk(spec.healthcheck)
        if spec.log_driver:
            kwargs["log_config"] = {"type": spec.log_driver, "config": dict(spec.log_options or {})}
        if spec.wires_networks:
            self._create_wired(spec, kwargs)
            return
        try:
            self._c.containers.run(**kwargs)
        except Exception as exc:
            self._discard_unstarted(str(kwargs["name"]), spec.config_hash, exc)
            raise

    def _discard_unstarted(self, name: str, config_hash: str, error: Exception) -> None:
        """Remove what a failed ``containers.run`` left: created, but not started.

        The SDK creates first and starts second, so a start that fails (a port
        in use, a bad mount) leaves a container with the new config hash.

        ``run`` does not say which of the two failed, so this must not touch a
        container that was there before. Docker's 409 is a name conflict: the
        name belongs to another container. Otherwise only one that never ran
        and carries this very config hash goes; a live one is ``running``.
        """
        if getattr(error, "status_code", None) == 409:
            return
        try:
            ctr = self._c.containers.get(name)
            if ctr.status == "created" and (ctr.labels or {}).get(_HASH_LABEL) == config_hash:
                ctr.remove(force=True)
        except Exception:  # noqa: BLE001 - never mask the start error; the planner recreates it
            pass

    def _create_wired(self, spec: ContainerSpec, kwargs: dict[str, Any]) -> None:
        """Create, attach every network (fixed addresses where pinned), then start.

        ``containers.run`` takes one network and no address, so a second network
        used to be dropped without a word. The container is created on the
        first network, which is detached and attached again when it has a fixed
        address (the SDK's create cannot set one on every version), every other
        network is attached, and only then does the container start: it never
        runs without its networks. A failure removes the half-made container, so
        the next run sees it missing and creates it again instead of leaving a
        stopped container that the planner would leave alone.
        """
        kwargs = {k: v for k, v in kwargs.items() if k != "detach"}
        ctr = self._c.containers.create(**kwargs)
        try:
            first, *rest = spec.networks
            pinned = dict(spec.network_ips)
            if first in pinned:
                net = self._c.networks.get(first)
                net.disconnect(ctr)
                net.connect(ctr, ipv4_address=pinned[first])
            for name in rest:
                if name in pinned:
                    self._c.networks.get(name).connect(ctr, ipv4_address=pinned[name])
                else:
                    self._c.networks.get(name).connect(ctr)
            ctr.start()
        except Exception:
            try:
                ctr.remove(force=True)
            except docker.errors.APIError:
                pass
            raise

    def run_release(self, spec: ContainerSpec, *, timeout: float) -> tuple[int | None, str]:
        name = f"{spec.name}{RELEASE_SUFFIX}"
        self._remove_release(name, spec.name)
        kwargs: dict[str, Any] = {
            "name": name,
            "image": spec.image,
            "detach": True,
            "environment": dict(spec.env),
            "labels": {RELEASE_LABEL: spec.name},
        }
        kwargs.update(release_command_kwargs(spec.release))
        if spec.network_mode:
            kwargs["network_mode"] = spec.network_mode
        elif spec.networks:
            kwargs["network"] = spec.networks[0]
        if spec.volumes:
            kwargs["volumes"] = list(spec.volumes)
        if spec.user:
            kwargs["user"] = spec.user
        if spec.mem_limit:
            kwargs["mem_limit"] = spec.mem_limit
        if spec.memswap_limit:
            kwargs["memswap_limit"] = spec.memswap_limit
        if spec.nano_cpus:
            kwargs["nano_cpus"] = spec.nano_cpus
        if spec.shm_size:
            kwargs["shm_size"] = spec.shm_size
        if spec.dns:
            kwargs["dns"] = list(spec.dns)
        if spec.cap_drop:
            kwargs["cap_drop"] = list(spec.cap_drop)
        if spec.security_opt:
            kwargs["security_opt"] = list(spec.security_opt)
        if spec.cap_add:
            kwargs["cap_add"] = list(spec.cap_add)
        if spec.read_only:
            kwargs["read_only"] = True
        if spec.tmpfs:
            kwargs["tmpfs"] = tmpfs_to_sdk(spec.tmpfs)
        if spec.wires_networks:
            create_kwargs = {k: v for k, v in kwargs.items() if k != "detach"}
            ctr = self._c.containers.create(**create_kwargs)
            try:
                # Secondary networks only (no pinned IPv4): the live container
                # is still running and holds any fixed address.
                for net_name in spec.networks[1:]:
                    self._c.networks.get(net_name).connect(ctr)
                ctr.start()
                return self._wait_release(ctr, timeout=timeout)
            finally:
                try:
                    ctr.remove(force=True)
                except docker.errors.NotFound:
                    pass
        ctr = self._c.containers.run(**kwargs)
        try:
            return self._wait_release(ctr, timeout=timeout)
        finally:
            try:
                ctr.remove(force=True)
            except docker.errors.NotFound:
                pass

    def _wait_release(self, ctr: Any, *, timeout: float) -> tuple[int | None, str]:
        try:
            result = ctr.wait(timeout=timeout)
        except Exception:  # noqa: BLE001 - the SDK raises the transport's read timeout
            return None, self._tail(ctr)
        return int((result or {}).get("StatusCode", 1)), self._tail(ctr)

    @staticmethod
    def _tail(ctr: Any) -> str:
        try:
            raw = ctr.logs(tail=20)
        except Exception:  # noqa: BLE001 - the logs only explain a failure
            return ""
        return raw.decode("utf-8", "replace").strip() if isinstance(raw, bytes) else str(raw)

    def _remove_release(self, name: str, of: str) -> None:
        """Remove a finished release container a crashed run left.

        Never a container of another owner, and never one that still runs: a
        webhook build may be running its migration right now, and a force
        remove would kill it. A running one fails this release instead.
        """
        try:
            ctr = self._c.containers.get(name)
        except docker.errors.NotFound:
            return
        if (ctr.labels or {}).get(RELEASE_LABEL) != of:
            raise RuntimeError(
                f"a container named {name} exists and is not the release container of {of}"
            )
        status = getattr(ctr, "status", None)
        if status not in _FINISHED:
            raise RuntimeError(
                f"the release container {name} is still {status or 'running'}, so another "
                f"release of {of} may be running; wait for it to end, or remove it with "
                f"`docker rm -f {name}` if it is stuck"
            )
        try:
            ctr.remove(force=True)
        except docker.errors.NotFound:
            pass
        except docker.errors.APIError as err:
            # Docker answers 409 when a removal is already in progress: the
            # container is going away, which is what this call wanted.
            if status != "removing" or getattr(err, "status_code", None) != 409:
                raise

    def start(self, name: str) -> None:
        self._c.containers.get(name).start()

    def stop(self, name: str, *, timeout: int = 10) -> None:
        # Absent is as stopped as it gets; an exited container answers 304,
        # which the SDK does not raise on.
        try:
            self._c.containers.get(name).stop(timeout=timeout)
        except docker.errors.NotFound:
            pass

    def remove(self, name: str) -> None:
        try:
            self._c.containers.get(name).remove(force=True)
        except docker.errors.NotFound:
            pass

    def flush_logs(
        self, unit: str, *, timeout: float, systemctl: str = "/usr/bin/systemctl"
    ) -> None:
        # The reconciler runs as the app user; the archiver needs root. See
        # logflush for how the start is requested and why the limit is polled.
        flush_unit(unit, limit=timeout, systemctl=systemctl)

    def rename(self, old: str, new: str) -> None:
        self._c.containers.get(old).rename(new)

    def inspect(self, name: str) -> ContainerState:
        try:
            ctr = self._c.containers.get(name)
        except docker.errors.NotFound:
            return ContainerState(name=name, exists=False)
        return parse_state(
            ctr.attrs,
            managed_label=self._managed_label,
            hash_label=_HASH_LABEL,
            local_image_id=self._local_image_id((ctr.attrs.get("Config") or {}).get("Image"), {}),
        )

    def logs(self, name: str, *, tail: int = 200) -> str:
        # NotFound propagates on purpose: bayd's /v1/logs route turns it into a
        # 404, and forensics catches it. An "" here would read as "no output".
        raw = self._c.containers.get(name).logs(tail=tail)
        return raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)

    def inspect_raw(self, name: str) -> dict[str, Any]:
        try:
            ctr = self._c.containers.get(name)
        except docker.errors.NotFound:
            return {}
        return dict(ctr.attrs)

    def pull(self, image: str) -> None:
        # present-aware: only contact the registry when the image is absent
        try:
            self._c.images.get(image)
        except docker.errors.ImageNotFound:
            self._c.images.pull(image)
