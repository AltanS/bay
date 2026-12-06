"""SdkDockerClient.run_release leaves a running release container alone.

A webhook build may be running the release migration when `bay up` starts the
next one. The leftover cleanup must not force-remove that container: it removes
only a finished one that carries this service's label, and fails the release
for anything else.
"""

from __future__ import annotations

from typing import Any

import docker
import pytest

from bay_reconcile.models import RELEASE_LABEL, ContainerSpec
from bay_reconcile.sdk_client import SdkDockerClient


class _Container:
    def __init__(self, *, status: str = "exited", labels: dict[str, str] | None = None,
                 exit_code: int = 0, remove_error: Exception | None = None) -> None:
        self.remove_error = remove_error
        self.status = status
        self.labels = labels or {}
        self.exit_code = exit_code
        self.removed: list[bool] = []

    def wait(self, timeout: float | None = None) -> dict[str, int]:
        return {"StatusCode": self.exit_code}

    def logs(self, tail: int = 20) -> bytes:
        return b"migrated"

    def remove(self, force: bool = False) -> None:
        self.removed.append(force)
        if self.remove_error is not None:
            raise self.remove_error


class _Containers:
    def __init__(self, existing: dict[str, _Container]) -> None:
        self.existing = existing
        self.started: list[dict[str, Any]] = []
        self.new = _Container()

    def get(self, name: str) -> _Container:
        if name not in self.existing:
            raise docker.errors.NotFound(f"No such container: {name}")
        return self.existing[name]

    def run(self, **kwargs: Any) -> _Container:
        self.started.append(kwargs)
        return self.new


class _Daemon:
    def __init__(self, existing: dict[str, _Container]) -> None:
        self.containers = _Containers(existing)


def _client(existing: dict[str, _Container]) -> tuple[SdkDockerClient, _Daemon]:
    client = SdkDockerClient.__new__(SdkDockerClient)
    daemon = _Daemon(existing)
    client._c = daemon  # type: ignore[attr-defined]
    return client, daemon


def _spec() -> ContainerSpec:
    return ContainerSpec(
        name="web", image="web:latest", type="service", config_hash="h", release="bin/migrate"
    )


def test_run_release_without_a_leftover_runs_and_cleans_up() -> None:
    client, daemon = _client({})
    assert client.run_release(_spec(), timeout=30) == (0, "migrated")
    assert daemon.containers.started[0]["name"] == "web-release"
    assert daemon.containers.new.removed == [True]


@pytest.mark.parametrize("status", ["created", "exited", "dead", "removing"])
def test_a_finished_leftover_is_removed(status: str) -> None:
    old = _Container(status=status, labels={RELEASE_LABEL: "web"})
    client, daemon = _client({"web-release": old})
    assert client.run_release(_spec(), timeout=30)[0] == 0
    assert old.removed == [True]
    assert len(daemon.containers.started) == 1


@pytest.mark.parametrize("status", ["running", "restarting", "paused"])
def test_a_running_leftover_fails_the_release_and_survives(status: str) -> None:
    old = _Container(status=status, labels={RELEASE_LABEL: "web"})
    client, daemon = _client({"web-release": old})
    with pytest.raises(RuntimeError, match="web-release") as err:
        client.run_release(_spec(), timeout=30)
    assert status in str(err.value)
    assert old.removed == []
    assert daemon.containers.started == []


def test_a_container_of_another_owner_is_never_removed() -> None:
    other = _Container(status="exited", labels={RELEASE_LABEL: "api"})
    client, daemon = _client({"web-release": other})
    with pytest.raises(RuntimeError, match="not the release container of web"):
        client.run_release(_spec(), timeout=30)
    assert other.removed == [] and daemon.containers.started == []


def test_a_leftover_gone_before_the_remove_is_fine() -> None:
    old = _Container(status="exited", labels={RELEASE_LABEL: "web"},
                     remove_error=docker.errors.NotFound("gone"))
    client, daemon = _client({"web-release": old})
    assert client.run_release(_spec(), timeout=30)[0] == 0
    assert len(daemon.containers.started) == 1


def _conflict() -> docker.errors.APIError:
    response = type("R", (), {"status_code": 409, "reason": "Conflict", "content": b"",
                              "json": lambda self: {}})()
    return docker.errors.APIError("removal in progress", response=response)


def test_a_leftover_already_being_removed_is_tolerated() -> None:
    old = _Container(status="removing", labels={RELEASE_LABEL: "web"}, remove_error=_conflict())
    client, daemon = _client({"web-release": old})
    assert client.run_release(_spec(), timeout=30)[0] == 0
    assert len(daemon.containers.started) == 1


def test_a_conflict_on_a_non_removing_leftover_still_raises() -> None:
    old = _Container(status="exited", labels={RELEASE_LABEL: "web"}, remove_error=_conflict())
    client, _ = _client({"web-release": old})
    with pytest.raises(docker.errors.APIError):
        client.run_release(_spec(), timeout=30)


# ── run_release full wiring (networks, resources, hardening) ──────────────


class _WiredContainer(_Container):
    def __init__(self, *, start_error: Exception | None = None) -> None:
        super().__init__()
        self.events: list[str] = []
        self.start_error = start_error

    def start(self) -> None:
        self.events.append("start")
        if self.start_error is not None:
            raise self.start_error

    def wait(self, timeout: float | None = None) -> dict[str, int]:
        self.events.append("wait")
        return super().wait(timeout=timeout)

    def logs(self, tail: int = 20) -> bytes:
        self.events.append("logs")
        return super().logs(tail=tail)

    def remove(self, force: bool = False) -> None:
        self.events.append("remove")
        super().remove(force=force)


class _WiredNetwork:
    def __init__(
        self,
        name: str,
        events: list[tuple[str, Any]],
        *,
        fail: bool = False,
    ) -> None:
        self.name = name
        self.events = events
        self.fail = fail

    def connect(self, ctr: Any, **kwargs: Any) -> None:
        self.events.append(("connect", self.name, kwargs))
        if self.fail:
            raise docker.errors.APIError(f"cannot connect {self.name}")


class _WiredNetworks:
    def __init__(self, events: list[tuple[str, Any]], *, fail_net: str | None = None) -> None:
        self.events = events
        self.fail_net = fail_net

    def get(self, name: str) -> _WiredNetwork:
        return _WiredNetwork(name, self.events, fail=(name == self.fail_net))


class _WiredContainers(_Containers):
    def __init__(self, ctr: _WiredContainer, events: list[tuple[str, Any]]) -> None:
        super().__init__({})
        self.created: list[dict[str, Any]] = []
        self.wired_ctr = ctr
        self.events = events

    def create(self, **kwargs: Any) -> _WiredContainer:
        self.events.append(("create", kwargs["name"]))
        self.created.append(kwargs)
        return self.wired_ctr


class _WiredDaemon:
    def __init__(self, ctr: _WiredContainer, *, fail_net: str | None = None) -> None:
        self.events: list[tuple[str, Any]] = []
        self.containers = _WiredContainers(ctr, self.events)
        self.networks = _WiredNetworks(self.events, fail_net=fail_net)


def test_run_release_forwards_resource_and_hardening_fields() -> None:
    client, daemon = _client({})
    spec = ContainerSpec(
        name="web",
        image="web:latest",
        type="service",
        config_hash="h",
        release="bin/migrate",
        networks=("services",),
        volumes=("/data:/data",),
        user="1000:1000",
        mem_limit="512m",
        memswap_limit="1g",
        nano_cpus=1_500_000_000,
        shm_size=268_435_456,
        dns=("1.1.1.1", "9.9.9.9"),
        cap_drop=("ALL",),
        cap_add=("NET_BIND_SERVICE",),
        security_opt=("no-new-privileges:true",),
        read_only=True,
        tmpfs=("/tmp:size=64m", "/run"),
    )
    assert client.run_release(spec, timeout=30) == (0, "migrated")
    kw = daemon.containers.started[0]
    assert kw["network"] == "services"
    assert kw["volumes"] == ["/data:/data"]
    assert kw["user"] == "1000:1000"
    assert kw["mem_limit"] == "512m"
    assert kw["memswap_limit"] == "1g"
    assert kw["nano_cpus"] == 1_500_000_000
    assert kw["shm_size"] == 268_435_456
    assert kw["dns"] == ["1.1.1.1", "9.9.9.9"]
    assert kw["cap_drop"] == ["ALL"]
    assert kw["cap_add"] == ["NET_BIND_SERVICE"]
    assert kw["security_opt"] == ["no-new-privileges:true"]
    assert kw["read_only"] is True
    assert kw["tmpfs"] == {"/tmp": "size=64m", "/run": ""}


def test_run_release_wires_secondary_networks_then_starts_waits_and_removes() -> None:
    ctr = _WiredContainer()
    daemon = _WiredDaemon(ctr)
    client = SdkDockerClient(client=daemon)
    spec = ContainerSpec(
        name="api",
        image="api:latest",
        type="service",
        config_hash="h",
        release="bin/migrate",
        networks=("services", "egress-net", "db-net"),
        network_ips={"egress-net": "172.30.0.2"},
        dns=("10.0.0.2",),
        read_only=True,
    )
    code, tail = client.run_release(spec, timeout=45)
    assert (code, tail) == (0, "migrated")
    assert len(daemon.containers.created) == 1
    kw = daemon.containers.created[0]
    assert "detach" not in kw
    assert kw["network"] == "services"
    assert kw["dns"] == ["10.0.0.2"]
    assert kw["read_only"] is True
    # Secondary networks connected without fixed IPs (live container holds them).
    assert daemon.events == [
        ("create", "api-release"),
        ("connect", "egress-net", {}),
        ("connect", "db-net", {}),
    ]
    assert ctr.events == ["start", "wait", "logs", "remove"]


def test_run_release_wired_cleans_up_container_on_connect_or_start_failure() -> None:
    ctr = _WiredContainer()
    daemon = _WiredDaemon(ctr, fail_net="egress-net")
    client = SdkDockerClient(client=daemon)
    spec = ContainerSpec(
        name="api",
        image="api:latest",
        type="service",
        config_hash="h",
        release="bin/migrate",
        networks=("services", "egress-net"),
    )
    with pytest.raises(docker.errors.APIError, match="egress-net"):
        client.run_release(spec, timeout=30)
    assert ctr.events == ["remove"]

    ctr2 = _WiredContainer(start_error=docker.errors.APIError("start boom"))
    daemon2 = _WiredDaemon(ctr2)
    client2 = SdkDockerClient(client=daemon2)
    with pytest.raises(docker.errors.APIError, match="start boom"):
        client2.run_release(spec, timeout=30)
    assert ctr2.events == ["start", "remove"]


# ── SdkDockerClient thread-safety and start() ─────────────────────────────


def test_sdk_client_uses_thread_local_docker_client_per_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    created: list[object] = []
    lock = threading.Lock()

    def fake_from_env() -> object:
        inst = object()
        with lock:
            created.append(inst)
        return inst

    monkeypatch.setattr(docker, "from_env", fake_from_env)
    sdk = SdkDockerClient()
    # Lazily constructed: nothing created in __init__.
    assert created == []

    barrier = threading.Barrier(4)

    def worker() -> tuple[int, int]:
        barrier.wait(timeout=5)
        first = id(sdk._c)
        second = id(sdk._c)
        return first, second

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: worker(), range(4)))

    # Each thread reuses its own client across calls, and all 4 threads get distinct clients.
    assert all(first == second for first, second in results)
    assert len({first for first, _ in results}) == 4
    assert len(created) == 4


def test_sdk_client_start_calls_container_start() -> None:
    ctr = _WiredContainer()
    client, _ = _client({"db": ctr})
    client.start("db")
    assert ctr.events == ["start"]
