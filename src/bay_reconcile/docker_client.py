"""DockerClient boundary: the single seam between the pure planner
and the docker daemon.

The executor (S4) depends only on this Protocol, so tests substitute a
FakeDockerClient with no daemon, and the real SDK-backed implementation
(``SdkDockerClient``, added in S4) is the only place that imports ``docker``.
"""
from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from .models import ContainerSpec, ContainerState


class DockerClient(Protocol):
    """The minimal docker surface the reconciler needs.

    ``observe`` is the batched read that collapses the Ansible per-container
    inspects into one call; everything else is a targeted mutation used only
    when the plan calls for a change.
    """

    def observe(self, managed_label: str) -> dict[str, ContainerState]:
        """Return every container keyed by name, from one ``list(all=True)``."""
        ...

    def create(self, spec: ContainerSpec, *, name_override: str | None = None) -> None:
        """Create and start a container from ``spec`` (optionally under a
        canary name via ``name_override``)."""
        ...

    def start(self, name: str) -> None: ...

    def stop(self, name: str, *, timeout: int = 10) -> None: ...

    def remove(self, name: str) -> None: ...

    def flush_logs(
        self, unit: str, *, timeout: float, systemctl: str = "/usr/bin/systemctl"
    ) -> None:
        """Run the host log archiver unit ``unit`` once, for at most ``timeout`` seconds.

        Called after ``stop`` and before ``remove`` of a container that has a
        log archive, so the lines Docker still holds reach the archive before
        ``remove`` deletes them. Raises on a failure or a timeout; the executor
        logs it and goes on.
        """
        ...

    def rename(self, old: str, new: str) -> None: ...

    def inspect(self, name: str) -> ContainerState:
        """Re-read a single container (used to poll canary health)."""
        ...

    def pull(self, image: str) -> None:
        """Ensure ``image`` is present locally (no-op when already present)."""
        ...

    def run_release(self, spec: ContainerSpec, *, timeout: float) -> tuple[int | None, str]:
        """Run ``spec.release`` once in a one-shot container and remove it.

        The container is ``<name>-release`` (``models.RELEASE_SUFFIX``): the
        spec's image, env, volumes, network and user, no ports, and only the
        label ``models.RELEASE_LABEL``. A string release runs as
        ``/bin/sh -c`` with the image entrypoint overridden; a list keeps the
        image ENTRYPOINT and is passed as its arguments
        (``models.release_command_kwargs``). Returns ``(exit code, last log
        lines)``; the exit code is None when the run passed ``timeout`` seconds.
        """
        ...


@runtime_checkable
class DiagnosticDockerClient(DockerClient, Protocol):
    """A DockerClient that can also read container logs and raw inspect data.

    Kept apart from ``DockerClient`` because the reconciler never needs these
    reads: bayd's log route and crash forensics look them up as optional hooks,
    so a client without them still satisfies ``DockerClient``.
    """

    def logs(self, name: str, *, tail: int = 200) -> str:
        """Return the last ``tail`` lines of stdout and stderr, unscrubbed.

        Raises when the container does not exist, so a caller can tell a
        missing container from one that logged nothing.
        """
        ...

    def inspect_raw(self, name: str) -> dict[str, Any]:
        """Return the docker inspect attrs of ``name``, or ``{}`` when it is absent.

        The attrs hold the container's environment, secrets included. Never
        log them or return them to a caller whole.
        """
        ...
