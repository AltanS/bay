"""Single-container swap CLI tests (``python3 -m bay_reconcile.swap``).

Covers canary swaps, safe rename-to-rollback recreates, fail-closed canary
behavior, recreate rollback on create failure, ``env_file`` parsing/merging,
``com.bay.config-hash`` carrying, and CLI flag wiring.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

import bay_reconcile.sdk_client as sdk_mod
from bay_reconcile import ContainerSpec, ContainerState
from bay_reconcile.swap import main, parse_env_file


class _FakeSwapClient:
    def __init__(
        self,
        initial: dict[str, ContainerState] | None = None,
        *,
        canary_health: str | None = "healthy",
        fail_create: Exception | None = None,
    ) -> None:
        self._state: dict[str, ContainerState] = dict(initial or {})
        self.calls: list[tuple[object, ...]] = []
        self.created_specs: list[tuple[str, ContainerSpec]] = []
        self._canary_health = canary_health
        self._fail_create = fail_create
        self._lock = threading.Lock()

    def observe(self, managed_label: str) -> dict[str, ContainerState]:
        with self._lock:
            return dict(self._state)

    def create(self, spec: ContainerSpec, *, name_override: str | None = None) -> None:
        name = name_override or spec.name
        with self._lock:
            self.calls.append(("create", name))
            self.created_specs.append((name, spec))
            if self._fail_create is not None:
                raise self._fail_create
            self._state[name] = ContainerState(
                name=name,
                exists=True,
                image=spec.image,
                config_hash=spec.config_hash,
                status="running",
                health=self._canary_health,
                managed=True,
                env=dict(spec.env),
            )

    def start(self, name: str) -> None:
        with self._lock:
            self.calls.append(("start", name))
            if name in self._state:
                cur = self._state[name]
                self._state[name] = ContainerState(
                    name=name,
                    exists=True,
                    image=cur.image,
                    config_hash=cur.config_hash,
                    status="running",
                    health=cur.health,
                    managed=cur.managed,
                )

    def stop(self, name: str, *, timeout: int = 10) -> None:
        with self._lock:
            self.calls.append(("stop", name, timeout))
            if name in self._state:
                cur = self._state[name]
                self._state[name] = ContainerState(
                    name=name,
                    exists=True,
                    image=cur.image,
                    config_hash=cur.config_hash,
                    status="exited",
                    health=cur.health,
                    managed=cur.managed,
                )

    def remove(self, name: str) -> None:
        with self._lock:
            self.calls.append(("remove", name))
            self._state.pop(name, None)

    def flush_logs(
        self, unit: str, *, timeout: float, systemctl: str = "/usr/bin/systemctl"
    ) -> None:
        with self._lock:
            self.calls.append(("flush_logs", unit, timeout, systemctl))

    def rename(self, old: str, new: str) -> None:
        with self._lock:
            self.calls.append(("rename", old, new))
            if old in self._state:
                cur = self._state.pop(old)
                self._state[new] = ContainerState(
                    name=new,
                    exists=True,
                    image=cur.image,
                    config_hash=cur.config_hash,
                    status=cur.status,
                    health=cur.health,
                    managed=cur.managed,
                )

    def inspect(self, name: str) -> ContainerState:
        with self._lock:
            return self._state.get(name) or ContainerState(name=name, exists=False)

    def pull(self, image: str) -> None:
        with self._lock:
            self.calls.append(("pull", image))

    def run_release(self, spec: ContainerSpec, *, timeout: float) -> tuple[int | None, str]:
        with self._lock:
            self.calls.append(("release", spec.name, spec.image, timeout))
        return 0, "ok"


def _write_spec(tmp_path: Path, data: dict[str, Any]) -> str:
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def _patch_client(monkeypatch: pytest.MonkeyPatch, fake: _FakeSwapClient) -> None:
    monkeypatch.setattr(sdk_mod, "SdkDockerClient", lambda **kw: fake)


def test_parse_env_file_handles_comments_blanks_equals_and_escaped_dollars() -> None:
    content = (
        "# comment\n"
        "\n"
        "PLAIN=hello\n"
        "WITH_EQ=a=b=c\n"
        "ESCAPED=p$$ss$$word\n"
        "  SPACED_KEY = value  \n"
        "INVALID_LINE_WITHOUT_EQUALS\n"
    )
    assert parse_env_file(content) == {
        "PLAIN": "hello",
        "WITH_EQ": "a=b=c",
        "ESCAPED": "p$ss$word",
        "SPACED_KEY": " value",
    }


def test_swap_cli_canary_success(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _FakeSwapClient(
        {
            "web": ContainerState(
                "web", exists=True, image="acme/web:old", config_hash="h-old", status="running"
            )
        }
    )
    _patch_client(monkeypatch, fake)
    spec_path = _write_spec(
        tmp_path,
        {
            "name": "web",
            "image": "acme/web:old",
            "type": "service",
            "config_hash": "h-spec",
            "zero_downtime": True,
            "build": True,
        },
    )

    code = main([spec_path, "--image", "acme/web:1111aaaa2222", "--canary-timeout", "5"])
    assert code == 0
    assert "canary-swapped web" in capsys.readouterr().out
    assert ("create", "web-new") in fake.calls
    assert ("rename", "web-new", "web") in fake.calls
    state = fake.inspect("web")
    assert state.image == "acme/web:1111aaaa2222"
    assert state.config_hash == "h-spec"


def test_swap_cli_canary_failure_leaves_old_container_untouched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _FakeSwapClient(
        {
            "web": ContainerState(
                "web",
                exists=True,
                image="acme/web:old",
                config_hash="h-old",
                status="running",
                health="healthy",
            )
        },
        canary_health="unhealthy",
    )
    _patch_client(monkeypatch, fake)
    spec_path = _write_spec(
        tmp_path,
        {
            "name": "web",
            "image": "acme/web:old",
            "type": "service",
            "config_hash": "h-old",
            "zero_downtime": True,
            "build": True,
        },
    )

    code = main([spec_path, "--image", "acme/web:bad", "--canary-timeout", "0.02"])
    assert code == 1
    err = capsys.readouterr().err
    assert "_CanaryUnhealthy" in err
    assert "health=unhealthy" in err
    state = fake.inspect("web")
    assert state.image == "acme/web:old"
    assert state.status == "running"
    assert not fake.inspect("web-new").exists


@pytest.mark.parametrize(
    "extra",
    [
        {"zero_downtime": False},
        {"zero_downtime": True, "ports": ["127.0.0.1:8080:8080"]},
        {"zero_downtime": True, "network_mode": "host"},
    ],
)
def test_swap_cli_uses_safe_recreate_when_canary_unsafe_or_disabled(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra: dict[str, Any],
) -> None:
    fake = _FakeSwapClient(
        {"api": ContainerState("api", exists=True, image="acme/api:old", config_hash="h1")}
    )
    _patch_client(monkeypatch, fake)
    spec_path = _write_spec(
        tmp_path,
        {
            "name": "api",
            "image": "acme/api:old",
            "type": "service",
            "config_hash": "h1",
            "build": True,
            **extra,
        },
    )

    code = main([spec_path, "--image", "acme/api:new", "--stop-timeout", "15"])
    assert code == 0
    assert "recreated api" in capsys.readouterr().out
    assert ("rename", "api", "api-bay-rollback") in fake.calls
    assert ("create", "api") in fake.calls
    assert ("remove", "api-bay-rollback") in fake.calls
    assert fake.inspect("api").image == "acme/api:new"


def test_swap_cli_recreate_failure_restores_rollback_container(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _FakeSwapClient(
        {
            "api": ContainerState(
                "api", exists=True, image="acme/api:old", config_hash="h1", status="running"
            )
        },
        fail_create=RuntimeError("port bind failed"),
    )
    _patch_client(monkeypatch, fake)
    spec_path = _write_spec(
        tmp_path,
        {
            "name": "api",
            "image": "acme/api:old",
            "type": "service",
            "config_hash": "h1",
            "zero_downtime": False,
            "build": True,
        },
    )

    code = main([spec_path, "--image", "acme/api:bad", "--stop-timeout", "10"])
    assert code == 1
    assert "port bind failed" in capsys.readouterr().err
    assert ("rename", "api-bay-rollback", "api") in fake.calls
    assert ("start", "api") in fake.calls
    restored = fake.inspect("api")
    assert restored.exists
    assert restored.image == "acme/api:old"
    assert restored.status == "running"


def test_swap_cli_loads_env_file_and_inherits_config_hash_from_live_container(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env_file = tmp_path / "web.env"
    env_file.write_text("# secret\nAPI_KEY=sec$$ret\nOVERRIDE=from-file\n", encoding="utf-8")

    fake = _FakeSwapClient(
        {
            "web": ContainerState(
                "web", exists=True, image="acme/web:old", config_hash="live-hash-123",
                status="running",
            )
        }
    )
    _patch_client(monkeypatch, fake)
    spec_path = _write_spec(
        tmp_path,
        {
            "name": "web",
            "image": "acme/web:old",
            "type": "service",
            "config_hash": "",
            "env": {"OVERRIDE": "from-spec"},
            "env_file": str(env_file),
            "zero_downtime": True,
            "build": True,
        },
    )

    code = main([spec_path, "--image", "acme/web:new"])
    assert code == 0
    _, created_spec = fake.created_specs[0]
    assert created_spec.config_hash == "live-hash-123"
    assert created_spec.env == {"API_KEY": "sec$ret", "OVERRIDE": "from-spec"}


def test_swap_cli_wires_release_and_log_flush_flags(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = _FakeSwapClient(
        {"web": ContainerState("web", exists=True, image="acme/web:old", config_hash="h1")}
    )
    _patch_client(monkeypatch, fake)
    spec_path = _write_spec(
        tmp_path,
        {
            "name": "web",
            "image": "acme/web:old",
            "type": "service",
            "config_hash": "h1",
            "zero_downtime": False,
            "build": True,
            "release": "bin/migrate",
        },
    )

    code = main(
        [
            spec_path,
            "--image",
            "acme/web:new",
            "--stop-timeout",
            "22.0",
            "--release-timeout",
            "99.5",
            "--log-flush-unit",
            "bay-logarchive",
            "--log-flush-timeout",
            "12.5",
            "--log-flush-systemctl",
            "/bin/systemctl",
        ]
    )
    assert code == 0
    assert ("release", "web", "acme/web:new", 99.5) in fake.calls
    assert ("stop", "web", 22) in fake.calls
    assert ("flush_logs", "bay-logarchive@web.service", 12.5, "/bin/systemctl") in fake.calls


def test_swap_cli_rejects_invalid_json_or_timeout_without_touching_docker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(**kw: Any) -> Any:
        raise AssertionError("SdkDockerClient must not be constructed on invalid input")

    monkeypatch.setattr(sdk_mod, "SdkDockerClient", boom)

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("[1, 2]", encoding="utf-8")
    assert main([str(bad_json), "--image", "x:1"]) == 1
    assert "must be an object" in capsys.readouterr().err

    good_json = _write_spec(
        tmp_path, {"name": "web", "image": "x:0", "type": "service", "config_hash": "h1"}
    )
    assert main([good_json, "--image", "x:1", "--stop-timeout", "0"]) == 1
    assert "--stop-timeout" in capsys.readouterr().err
