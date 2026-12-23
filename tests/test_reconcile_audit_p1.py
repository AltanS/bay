"""Regression tests for the reconciler findings of the 2026-12 audit (P1-01 to P1-12, P1-17).

One in-memory Docker with real container states (``created``, ``running``,
``exited``) and one fake SDK client. Time is fake: the executor's ``sleep``
only moves a clock, so a canary's settle time costs nothing here.
"""
from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import docker
import pytest

import bay_reconcile.executor as executor_mod
import bay_reconcile.sdk_client as sdk_mod
from bay_reconcile import (
    CanarySwap,
    ContainerSpec,
    ContainerState,
    Create,
    NoOp,
    Plan,
    ReconcilerConfig,
    Recreate,
    Remove,
    execute,
    plan,
    receipt,
)
from bay_reconcile.observe import desired_port_tuples, observed_port_tuples, parse_state
from bay_reconcile.planner import describe
from bay_reconcile.sdk_client import SdkDockerClient, _ports_to_sdk
from bay_reconcile.swap import main as swap_main


class Clock:
    """``time`` as the executor sees it: a sleep only moves the clock."""

    def __init__(self) -> None:
        self.now = 0.0

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(executor_mod, "time", SimpleNamespace(sleep=fake.sleep))
    return fake


class FakeDocker:
    """A Docker daemon in memory. ``fail`` maps ``(call, name)`` to errors, used up in order."""

    def __init__(self, *states: ContainerState, health: str | None = "healthy") -> None:
        self.state = {s.name: s for s in states}
        self.calls: list[tuple[str, ...]] = []
        self.health = health
        self.fail: dict[tuple[str, str], list[Exception]] = {}
        self.on_inspect: Callable[[ContainerState], ContainerState] = lambda s: s
        self.log_lines = "boot\nready\n"

    def _call(self, op: str, *names: str) -> None:
        self.calls.append((op, *names))
        errors = self.fail.get((op, names[0]))
        if errors:
            raise errors.pop(0)

    def create(self, spec: ContainerSpec, *, name_override: str | None = None) -> None:
        name = name_override or spec.name
        self._call("create", name)
        if name in self.state:
            raise RuntimeError(f"409 Conflict: the name {name} is in use")
        self.state[name] = ContainerState(
            name,
            exists=True,
            image=spec.image,
            config_hash=spec.config_hash,
            status="running",
            health=self.health,
            managed=True,
        )

    def start(self, name: str) -> None:
        self._call("start", name)
        self.state[name] = replace(self.state[name], status="running")

    def stop(self, name: str, *, timeout: int = 10) -> None:
        self._call("stop", name)
        if name in self.state:
            self.state[name] = replace(self.state[name], status="exited")

    def remove(self, name: str) -> None:
        self._call("remove", name)
        self.state.pop(name, None)

    def rename(self, old: str, new: str) -> None:
        self._call("rename", old, new)
        if old not in self.state:
            raise RuntimeError(f"404: no such container {old}")
        if new in self.state:
            raise RuntimeError(f"409 Conflict: the name {new} is in use")
        self.state[new] = replace(self.state.pop(old), name=new)

    def inspect(self, name: str) -> ContainerState:
        found = self.state.get(name)
        return self.on_inspect(found) if found else ContainerState(name, exists=False)

    def inspect_raw(self, name: str) -> dict[str, Any]:
        return {"State": {"ExitCode": 137, "OOMKilled": True}, "Config": {"Env": ["KEY=value"]}}

    def logs(self, name: str, *, tail: int = 200) -> str:
        return self.log_lines

    def pull(self, image: str) -> None:
        self.calls.append(("pull", image))

    def names(self) -> dict[str, str | None]:
        """Every container and the config hash it runs."""
        return {name: s.config_hash for name, s in sorted(self.state.items())}

    def changed(self) -> list[tuple[str, ...]]:
        """The calls that change a container."""
        return [c for c in self.calls if c[0] != "pull"]


def _state(name: str = "web", **over: Any) -> ContainerState:
    base: dict[str, Any] = {
        "exists": True,
        "image": "acme/web:1",
        "config_hash": "old",
        "status": "running",
        "managed": True,
    }
    return ContainerState(name, **{**base, **over})


def _spec(name: str = "web", **over: Any) -> ContainerSpec:
    base: dict[str, Any] = {
        "image": "acme/web:2",
        "type": "service",
        "config_hash": "new",
        "zero_downtime": True,
    }
    return ContainerSpec(name, **{**base, **over})


def _run(client: FakeDocker, *actions: Any, config: ReconcilerConfig | None = None) -> Any:
    return execute(Plan(tuple(actions)), client, config=config)  # type: ignore[arg-type]


def _api_error(status: int, text: str = "boom") -> docker.errors.APIError:
    answer = SimpleNamespace(status_code=status, reason=text, url="http+docker://test")
    return docker.errors.APIError(text, response=answer)


# --- P1-01: a container whose first start failed -------------------------------------------


class SdkContainer:
    def __init__(self, owner: SdkContainers, name: str, labels: dict[str, str], status: str):
        self.owner, self.name, self.labels, self.status = owner, name, labels, status

    def remove(self, *, force: bool = False) -> None:
        del self.owner.by_name[self.name]


class SdkContainers:
    """``client.containers`` where ``run`` creates first and starts second, as the SDK does."""

    def __init__(self, *, start_error: Exception | None = None) -> None:
        self.by_name: dict[str, SdkContainer] = {}
        self.start_error = start_error

    def add(self, name: str, labels: dict[str, str], status: str) -> None:
        self.by_name[name] = SdkContainer(self, name, labels, status)

    def run(self, **kwargs: Any) -> None:
        name = kwargs["name"]
        if name in self.by_name:
            raise _api_error(409, "Conflict")
        self.add(name, kwargs["labels"], "created")
        if self.start_error is not None:
            raise self.start_error
        self.by_name[name].status = "running"

    def get(self, name: str) -> SdkContainer:
        if name not in self.by_name:
            raise docker.errors.NotFound(name)
        return self.by_name[name]


def _sdk(containers: object) -> SdkDockerClient:
    return SdkDockerClient(client=SimpleNamespace(containers=containers, images=_NoImages()))


class _NoImages:
    def get(self, reference: str) -> object:
        raise docker.errors.ImageNotFound(reference)


def test_p1_01_failed_start_leaves_no_container() -> None:
    containers = SdkContainers(start_error=_api_error(500, "port is already allocated"))
    with pytest.raises(docker.errors.APIError, match="port is already allocated"):
        _sdk(containers).create(_spec())
    assert containers.by_name == {}


def test_p1_01_name_conflict_leaves_the_other_container() -> None:
    """Also when it looks the same: a 409 says that this call created nothing."""
    containers = SdkContainers()
    containers.add("web", {"com.bay.config-hash": "new"}, "created")
    with pytest.raises(docker.errors.APIError):
        _sdk(containers).create(_spec())
    assert list(containers.by_name) == ["web"]


def test_p1_01_error_before_the_create_leaves_a_live_container() -> None:
    class Unreachable(SdkContainers):
        def run(self, **kwargs: Any) -> None:
            raise _api_error(500, "daemon")

    containers = Unreachable()
    containers.add("web", {"com.bay.config-hash": "new"}, "running")
    with pytest.raises(docker.errors.APIError):
        _sdk(containers).create(_spec())
    assert containers.by_name["web"].status == "running"


@pytest.mark.parametrize(
    ("status", "kind"),
    [("created", Recreate), ("exited", NoOp), ("dead", NoOp), ("paused", NoOp), ("running", NoOp)],
)
def test_p1_01_only_a_never_started_container_is_recreated(status: str, kind: type) -> None:
    observed = {"web": _state(config_hash="new", status=status)}
    the_plan = plan([_spec()], observed)
    assert [type(a) for a in the_plan.actions] == [kind]
    if kind is Recreate:
        (row,) = describe(the_plan, [_spec()], observed)
        assert "stopped: the container was created but never started" in row["reasons"]


# --- P1-02: a leftover canary ---------------------------------------------------------------


def test_p1_02_stale_canary_does_not_block_the_swap() -> None:
    client = FakeDocker(_state(), _state("web-new", config_hash="older", status="exited"))
    report = _run(client, CanarySwap(_spec(), "changed"))
    assert report.ok, report.results[0].detail
    assert client.names() == {"web": "new"}


def test_p1_02_failed_canary_create_leaves_no_canary() -> None:
    class HalfCreate(FakeDocker):
        def create(self, spec: ContainerSpec, *, name_override: str | None = None) -> None:
            super().create(spec, name_override=name_override)
            raise RuntimeError("the start failed")

    client = HalfCreate(_state())
    report = _run(client, CanarySwap(_spec(), "changed"))
    assert not report.ok
    assert "the start failed" in report.results[0].detail
    assert client.names() == {"web": "old"}
    assert ("stop", "web") not in client.calls


@pytest.mark.parametrize("live", [None, "exited"])
def test_p1_02_a_canary_that_may_be_the_only_copy_stays_until_web_runs(live: str | None) -> None:
    states = [_state("web-new", config_hash="older")]
    if live:
        states.append(_state(status=live))
    client = FakeDocker(*states)
    report = _run(client, CanarySwap(_spec(), "changed"))
    assert report.ok, report.results[0].detail
    assert client.names() == {"web": "new"}
    assert client.calls.index(("create", "web")) < client.calls.index(("stop", "web-new"))


def test_p1_02_the_only_live_canary_survives_a_failed_create() -> None:
    client = FakeDocker(_state("web-new", config_hash="older"))
    client.fail["create", "web"] = [RuntimeError("no space left")]
    assert not _run(client, Create(_spec())).ok
    assert client.names() == {"web-new": "older"}
    assert client.state["web-new"].running


def test_p1_02_helper_containers_are_not_orphans() -> None:
    observed = {
        name: _state(name, config_hash="new")
        for name in ("web", "web-new", "web-bay-rollback", "gone", "gone-new")
    }
    the_plan = plan([_spec()], observed, remove_orphans=True)
    removed = sorted(a.name for a in the_plan.actions if isinstance(a, Remove))
    assert removed == ["gone", "gone-new"]


def test_p1_02_a_real_container_named_like_a_canary_is_left_alone() -> None:
    """``postgres`` and ``postgres-new`` are two legal accessories."""
    accessory = _spec("postgres", type="accessory", zero_downtime=False)
    client = FakeDocker(_state("postgres"), _state("postgres-new"))
    assert _run(client, Recreate(accessory, "changed")).ok
    assert client.names() == {"postgres": "new", "postgres-new": "old"}


# --- P1-03: zero downtime with something only one container can hold ------------------------


@pytest.mark.parametrize(
    ("extra", "bindings", "why"),
    [
        ({"ports": ("127.0.0.1:8080:8080",)}, ("127.0.0.1:8080",), "published ports"),
        ({"network_mode": "host"}, (), "host network"),
        ({"networks": ("edge",), "network_ips": {"edge": "172.20.0.2"}}, (), "fixed address"),
    ],
)
def test_p1_03_no_canary_for_a_held_resource(
    extra: dict[str, Any], bindings: tuple[str, ...], why: str
) -> None:
    spec = _spec(**extra)
    observed = {"web": _state(port_bindings=bindings)}
    the_plan = plan([spec], observed)
    (action,) = the_plan.actions
    assert isinstance(action, Recreate)
    assert why in action.reason
    (row,) = describe(the_plan, [spec], observed)
    assert f"zero_downtime: a short stop, no canary is possible ({why})" in row["reasons"]


def test_p1_03_a_service_without_ports_keeps_its_canary() -> None:
    (action,) = plan([_spec()], {"web": _state()}).actions
    assert isinstance(action, CanarySwap)


@pytest.mark.parametrize(
    ("extra", "created"),
    [
        ({}, "web-new"),
        ({"ports": ["127.0.0.1:8080:8080"]}, "web"),
        ({"networks": ["edge"], "network_ips": {"edge": "172.20.0.2"}}, "web"),
    ],
)
def test_p1_03_the_swap_cli_uses_the_same_rule(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, extra: dict[str, Any], created: str
) -> None:
    client = FakeDocker(_state())
    assert _swap(monkeypatch, tmp_path, client, **extra) == 0
    assert ("create", created) in client.calls


def _swap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, client: FakeDocker, **extra: Any
) -> int:
    monkeypatch.setattr(sdk_mod, "SdkDockerClient", lambda **kw: client)
    path = tmp_path / "spec.json"
    data = {"name": "web", "config_hash": "new", "zero_downtime": True, "build": True, **extra}
    path.write_text(json.dumps(data), encoding="utf-8")
    return swap_main([str(path), "--image", "acme/web:2"])


# --- P1-04: orphans after a failed change ---------------------------------------------------


def test_p1_04_orphans_stay_when_a_change_failed() -> None:
    client = FakeDocker(_state("web-old-name"))
    client.fail["create", "web"] = [RuntimeError("no such image")]
    report = _run(client, Create(_spec()), Remove("web-old-name", "orphaned"))

    assert not report.ok
    kept = next(r for r in report.results if isinstance(r.action, Remove))
    assert (kept.status, kept.detail) == ("skipped", "not removed: a change in this pass failed")
    assert not [c for c in client.calls if c[0] in ("stop", "remove")]

    written = receipt.build_receipt(
        meta={"env": "production", "box": "app-1", "reconcile_rc": 1},
        bundle={"containers": [{"name": "web", "image": "acme/web:2", "config_hash": "new"}]},
        report=report.to_dict(),
    )
    assert written["result"] == "failed"
    assert [c["name"] for c in written["containers"]] == ["web"]


def test_p1_04_orphans_go_when_every_change_worked() -> None:
    client = FakeDocker(_state("web-old-name"))
    report = _run(client, Create(_spec()), Remove("web-old-name", "orphaned"))
    assert report.ok
    assert client.names() == {"web": "new"}


# --- P1-05: a canary with no healthcheck ----------------------------------------------------


def test_p1_05_a_canary_that_dies_in_the_settle_time_fails(clock: Clock) -> None:
    client = FakeDocker(_state(), health=None)

    def dies_after_three_seconds(state: ContainerState) -> ContainerState:
        dead = state.name == "web-new" and clock.now >= 3
        return replace(state, status="exited") if dead else state

    client.on_inspect = dies_after_three_seconds
    report = _run(client, CanarySwap(_spec(), "changed"))
    assert not report.ok
    assert "status=exited" in report.results[0].detail
    assert client.names() == {"web": "old"}
    assert not [c for c in client.changed() if c[1] == "web"]


def test_p1_05_a_restart_in_the_settle_time_fails(clock: Clock) -> None:
    client = FakeDocker(_state(), health=None)
    client.on_inspect = lambda s: (
        replace(s, restart_count=1) if s.name == "web-new" and clock.now >= 5 else s
    )
    assert not _run(client, CanarySwap(_spec(), "changed")).ok
    assert client.names() == {"web": "old"}


def test_p1_05_a_steady_canary_passes_after_ten_seconds(clock: Clock) -> None:
    client = FakeDocker(_state(), health=None)
    # Shorter than the settle time, which has its own length.
    assert _run(
        client, CanarySwap(_spec(), "changed"), config=ReconcilerConfig(healthcheck_timeout=2)
    ).ok
    assert client.names() == {"web": "new"}
    assert clock.now == 10


def test_p1_05_a_healthy_canary_does_not_wait(clock: Clock) -> None:
    assert _run(FakeDocker(_state()), CanarySwap(_spec(), "changed")).ok
    assert clock.now == 0


# --- P1-06: the end of a swap ---------------------------------------------------------------


def test_p1_06_one_failed_rename_is_tried_again() -> None:
    client = FakeDocker(_state())
    client.fail["rename", "web-new"] = [RuntimeError("timeout")]
    report = _run(client, CanarySwap(_spec(), "changed"))
    assert report.ok, report.results[0].detail
    assert client.names() == {"web": "new"}
    assert [c for c in client.calls if c[0] == "create"] == [("create", "web-new")]
    assert ("stop", "web-new") not in client.calls


def test_p1_06_a_rename_that_worked_although_it_raised() -> None:
    class LateAnswer(FakeDocker):
        def rename(self, old: str, new: str) -> None:
            super().rename(old, new)
            raise RuntimeError("read timeout")

    client = LateAnswer(_state())
    assert _run(client, CanarySwap(_spec(), "changed")).ok
    assert client.names() == {"web": "new"}
    assert client.state["web"].running
    assert [c for c in client.calls if c[0] == "create"] == [("create", "web-new")]


def test_p1_06_a_failed_rescue_names_the_state() -> None:
    client = FakeDocker(_state())
    client.fail["rename", "web-new"] = [RuntimeError("daemon error")] * 5
    client.fail["create", "web"] = [RuntimeError("no space left")]
    report = _run(client, CanarySwap(_spec(), "changed"))
    assert not report.ok
    detail = report.results[0].detail
    assert "daemon error" in detail
    assert "no space left" in detail
    assert "now web is absent, web-new is absent" in detail


# --- P1-07: the rollback copy of a recreate -------------------------------------------------

PLAIN = {"zero_downtime": False}


def test_p1_07_the_only_copy_comes_back_when_the_create_fails() -> None:
    client = FakeDocker(_state("web-bay-rollback", status="exited"))
    client.fail["create", "web"] = [RuntimeError("no such image")]
    assert not _run(client, Recreate(_spec(**PLAIN), "changed")).ok
    assert client.names() == {"web": "old"}
    assert client.state["web"].running


def test_p1_07_create_restores_the_copy_too() -> None:
    """The planner sees no ``web`` after such a crash, so the action is a Create."""
    client = FakeDocker(_state("web-bay-rollback", status="exited"))
    client.fail["create", "web"] = [RuntimeError("no such image")]
    assert not _run(client, Create(_spec(**PLAIN))).ok
    assert client.names() == {"web": "old"}
    assert client.state["web"].running

    assert _run(client, Recreate(_spec(**PLAIN), "changed")).ok
    assert client.names() == {"web": "new"}


def test_p1_07_a_create_that_works_drops_the_copy() -> None:
    client = FakeDocker(_state("web-bay-rollback", status="exited"))
    assert _run(client, Create(_spec(**PLAIN))).ok
    assert client.names() == {"web": "new"}


def test_p1_07_a_failed_rename_starts_the_old_container_again() -> None:
    client = FakeDocker(_state())
    client.fail["rename", "web"] = [RuntimeError("daemon error")] * 5
    report = _run(client, Recreate(_spec(**PLAIN), "changed"))
    assert not report.ok
    assert "daemon error" in report.results[0].detail
    assert client.names() == {"web": "old"}
    assert client.state["web"].running
    assert not [c for c in client.calls if c[0] in ("create", "remove")]


def test_p1_07_a_never_started_container_does_not_replace_the_copy() -> None:
    """``web`` never ran, so the rollback copy is the good version."""
    client = FakeDocker(
        _state(config_hash="broken", status="created"), _state("web-bay-rollback", status="exited")
    )
    client.fail["create", "web"] = [RuntimeError("still broken")]
    assert not _run(client, Recreate(_spec(**PLAIN), "changed")).ok
    assert client.names() == {"web": "old"}
    assert client.state["web"].running


# --- P1-08: a container that goes away during the listing -----------------------------------


class _Listed:
    def __init__(self, name: str, error: Exception | None = None) -> None:
        self._name, self._error = name, error

    @property
    def attrs(self) -> dict[str, Any]:
        if self._error is not None:
            raise self._error
        return {"Name": f"/{self._name}", "State": {"Status": "running"}}


class _Listing:
    def __init__(self, *found: _Listed) -> None:
        self.found = found
        self.kwargs: dict[str, Any] = {}

    def list(self, **kwargs: Any) -> list[_Listed]:
        self.kwargs = kwargs
        return list(self.found)


def test_p1_08_a_vanished_container_is_skipped() -> None:
    listing = _Listing(_Listed("web"), _Listed("job", docker.errors.NotFound("job")), _Listed("db"))
    assert sorted(_sdk(listing).observe("bay.managed")) == ["db", "web"]
    assert listing.kwargs == {"all": True, "ignore_removed": True}


def test_p1_08_any_other_error_still_stops_the_plan() -> None:
    listing = _Listing(_Listed("web"), _Listed("db", _api_error(500)))
    with pytest.raises(docker.errors.APIError):
        _sdk(listing).observe("bay.managed")


# --- P1-09: port bindings -------------------------------------------------------------------


def test_p1_09_two_host_ports_for_one_container_port() -> None:
    assert _ports_to_sdk(["127.0.0.1:8080:80", "8081:80", "53:53/udp"]) == {
        "80/tcp": [("127.0.0.1", "8080"), "8081"],
        "53/udp": "53",
    }


def test_p1_09_an_ipv6_binding_is_published_and_does_not_drift() -> None:
    assert _ports_to_sdk(["[::1]:80:80"]) == {"80/tcp": ("::1", "80")}
    seen = observed_port_tuples({"80/tcp": [{"HostIp": "::1", "HostPort": "80"}]})
    assert desired_port_tuples(["[0:0:0:0:0:0:0:1]:80:80"]) == seen


@pytest.mark.parametrize("bad", ["::1:80:80", "[::1:80:80", "[nope]:80:80", "80:http", "w:x:y:z"])
def test_p1_09_a_bad_port_raises_before_any_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bad: str
) -> None:
    with pytest.raises(ValueError, match="port"):
        _ports_to_sdk([bad])
    with pytest.raises(ValueError, match="'web': port"):
        plan([_spec(ports=(bad,))], {"web": _state()})
    client = FakeDocker(_state())
    assert _swap(monkeypatch, tmp_path, client, ports=[bad]) == 1
    assert client.changed() == []


# --- P1-10: two stacks on one host ----------------------------------------------------------


def _labelled(name: str, stack: str | None) -> ContainerState:
    labels = {"bay.managed": "true"} | ({"bay.stack": stack} if stack else {})
    attrs = {"Name": f"/{name}", "Config": {"Labels": labels}, "State": {"Status": "running"}}
    return parse_state(attrs, managed_label="bay.managed")


@pytest.mark.parametrize(
    ("stack", "removed"),
    [("bay", ["mine", "unlabelled"]), (None, ["mine", "theirs", "unlabelled"])],
)
def test_p1_10_orphans_of_another_stack_stay(stack: str | None, removed: list[str]) -> None:
    observed = {
        "theirs": _labelled("theirs", "other"),
        "mine": _labelled("mine", "bay"),
        "unlabelled": _labelled("unlabelled", None),
    }
    the_plan = plan([], observed, remove_orphans=True, stack=stack)
    assert sorted(a.name for a in the_plan.actions if isinstance(a, Remove)) == removed


# --- P1-11: the receipt lock ----------------------------------------------------------------


def test_p1_11_a_lock_file_without_write_access_can_be_locked(tmp_path: Path) -> None:
    path = receipt.receipt_path("production", tmp_path)
    row = {"name": "web", "image": "acme/web:1", "commit": None}
    path.write_text(json.dumps({"containers": [row]}), encoding="utf-8")
    lock = tmp_path / ".production.lock"
    lock.touch()
    lock.chmod(0o444)
    inode = lock.stat().st_ino

    stamp = ["stamp", "--env", "production", "--name", "web", "--commit", "1111aaaa2222"]
    assert receipt.main([*stamp, "--image", "acme/web:1111aaaa2222", "--dir", str(tmp_path)]) == 0
    (written,) = json.loads(path.read_text(encoding="utf-8"))["containers"]
    assert written["commit"] == "1111aaaa2222"
    assert lock.stat().st_ino == inode  # a new file would be a second lock


def test_p1_11_a_new_lock_file_is_group_writable(tmp_path: Path) -> None:
    old = os.umask(0o077)
    try:
        with receipt._receipt_lock(receipt.receipt_path("production", tmp_path)):
            pass
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / ".production.lock").stat().st_mode) == 0o664


# --- P1-12: a missing env file --------------------------------------------------------------


def test_p1_12_a_missing_env_file_stops_the_swap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FakeDocker(_state())
    missing = tmp_path / "web.env"
    assert _swap(monkeypatch, tmp_path, client, env_file=str(missing)) == 1
    assert str(missing) in capsys.readouterr().err
    assert client.calls == []


def test_p1_12_an_empty_env_file_is_valid(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env_file = tmp_path / "web.env"
    env_file.touch()
    client = FakeDocker(_state())
    assert _swap(monkeypatch, tmp_path, client, env_file=str(env_file)) == 0
    assert client.names() == {"web": "new"}


# --- P1-17 (reconciler half): what a failed canary looked like -------------------------------


def test_p1_17_a_failed_canary_keeps_its_diagnostics() -> None:
    client = FakeDocker(_state(), health="unhealthy")
    client.log_lines = "Traceback: KEY=value\n"
    report = _run(client, CanarySwap(_spec(), "changed"))
    (result,) = report.results
    assert result.status == "failed"
    assert result.diagnostics == {
        "container_name": "web-new",
        "status": "running",
        "health": "unhealthy",
        "restart_count": 0,
        "exit_code": 137,
        "oom_killed": True,
        "image": "acme/web:2",
        "config_hash": "new",
        "log_tail": "Traceback: KEY=value\n",
    }
    # The log is not scrubbed, so it goes to no text that is stored or printed.
    assert "Traceback" not in json.dumps(report.to_dict())
    assert "Traceback" not in repr(report)


def test_p1_17_a_good_swap_has_no_diagnostics() -> None:
    (result,) = _run(FakeDocker(_state()), CanarySwap(_spec(), "changed")).results
    assert result.diagnostics is None
