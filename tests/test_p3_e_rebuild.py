"""Webhook rebuild script and swap seam (audit slice E).

P3-14 restart loops, P3-15 no release in a rollback, P3-16 label quoting,
P3-17a `$` in env files, P3-27 the tag after a failed swap, P3-28 commit tags of
build aliases, P3-29 the tag of a pulled image, P3-30 failures inside functions,
P3-31 the time limits.

Most tests render ``rebuild.sh`` and run the whole script against ``_World``: a
real git repo, real ``flock``, ``jq`` and ``timeout``, and a fake ``docker``
that keeps images, tags and containers in a JSON file.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
_TESTS = Path(__file__).resolve().parent
if str(_TESTS) not in sys.path:
    sys.path.insert(0, str(_TESTS))

import test_rebuild_config  # noqa: E402
from bay_filters import (  # noqa: E402  (path set above)
    bay_env_value,
    bay_traefik_labels,
    bay_watchtower_labels,
)
from helpers import make_ansible_env  # noqa: E402
from test_rebuild_config import TEMPLATE_DIR, _render_rebuild_sh  # noqa: E402

from bay_reconcile import swap as swapmod  # noqa: E402
from bay_reconcile import tomlhash  # noqa: E402
from bay_reconcile.executor import execute  # noqa: E402
from bay_reconcile.models import (  # noqa: E402
    ContainerSpec,
    ContainerState,
    Create,
    Plan,
    ReconcilerConfig,
    Recreate,
)

TASKS = ROOT / "roles" / "git_deploy" / "tasks"

# ── the fake box ────────────────────────────────────────────────────────────

#: Both `docker` and `python3` on PATH. State: $FAKE/state.json. Every docker
#: call goes to calls.jsonl, every bay_reconcile.swap call to swaps.jsonl.
_FAKE = r'''#!@PYTHON@ -I
import json, os, re, sys, time
from pathlib import Path

fake = Path(os.environ["FAKE"])
state_file = fake / "state.json"
state = json.loads(state_file.read_text())
me, argv = Path(sys.argv[0]).name, sys.argv[1:]


def done(code=0, out=""):
    state_file.write_text(json.dumps(state))
    if out:
        print(out)
    sys.exit(code)


def log(name, value):
    with (fake / name).open("a") as fh:
        fh.write(json.dumps(value) + "\n")


def resolve(ref):
    if ref in state["tags"]:
        return state["tags"][ref]
    return ref if ref in state["images"] else None


def start(name, ref):
    image = resolve(ref)
    box = {"image": image, "id": f"ctr-{image}", "running": "true", "restarting": "false",
           "restarts": 0, "health": "none"}
    box.update(state["on_start"].get(image, {}))
    state["containers"][name] = box


if me == "python3":
    if argv[:2] == ["-m", "bay_reconcile.swap"]:
        if "--help" in argv:
            if state["old_swap"]:
                done(0, "usage: swap [--image IMAGE]")
        else:
            log("swaps.jsonl", argv[2:])
            if state["swap_fails"]:
                print("release exited 1", file=sys.stderr)
                done(1)
            name = json.loads(Path(argv[2]).read_text())["name"]
            start(name, argv[argv.index("--image") + 1])
            done(0, "swapped")
    os.execv(sys.executable, [sys.executable, *argv])

log("calls.jsonl", argv)
cmd, rest = argv[0], argv[1:]
fmt = next((rest[i + 1] for i, a in enumerate(rest) if a in ("--format", "-f")), "")
for bad in state["fail"]:
    if re.search(bad, " ".join(argv)):
        print("fake docker: refused", file=sys.stderr)
        done(1)

if cmd == "image" and rest[0] == "inspect":
    image = resolve(rest[-1])
    if image is None:
        done(1)
    if fmt == "{{.Id}}":
        done(0, image)
    done(0, json.dumps([{"Id": image, "Config": {"Labels": state["images"][image]}}]))
if cmd == "inspect":
    box = state["containers"].get(rest[-1])
    if box is None:
        image = resolve(rest[-1])
        done(0, image) if image and fmt == "{{.Id}}" else done(1)
    if fmt == "{{.Image}}":
        done(0, box["image"])
    if fmt == "{{.Id}}":
        done(0, box["id"])
    if ".State.Health" in fmt:
        done(0, box["health"])
    if ".State.Running" in fmt:
        done(0, fmt.replace("{{.State.Running}}", box["running"])
             .replace("{{.State.Restarting}}", box["restarting"])
             .replace("{{.RestartCount}}", str(box["restarts"])))
    key = re.search(r'index \.Config\.Labels "([^"]+)"', fmt)
    done(0, (state["images"].get(box["image"]) or {}).get(key[1], "") if key else "")
if cmd == "tag":
    image = resolve(rest[0])
    if image is None:
        print(f"No such image: {rest[0]}", file=sys.stderr)
        done(1)
    state["tags"][rest[1]] = image
    done()
if cmd == "rmi":
    done(0 if state["tags"].pop(rest[0], None) else 1)
if cmd == "rm":
    done(0 if state["containers"].pop(rest[-1], None) else 1)
if cmd == "buildx" and rest[0] == "build":
    if state["build_sleep"]:
        time.sleep(state["build_sleep"])
    commit = next(a.split("=", 1)[1] for a in rest if a.startswith("com.bay.commit="))
    image = f"sha256:built-{commit}"
    state["images"][image] = {"com.bay.commit": commit,
                              "org.opencontainers.image.revision": commit}
    state["tags"][rest[rest.index("-t") + 1]] = image
    done()
if cmd in ("run", "create"):
    if "--env-file" in rest:
        env_file = rest[rest.index("--env-file") + 1]
        log("envs.jsonl", {"file": env_file, "text": Path(env_file).read_text()})
    if "--rm" not in rest:
        ref = next(a for a in rest if a in state["tags"])
        start(rest[rest.index("--name") + 1], ref)
    done()
done()
'''


class _World:
    """One box and one app repo. ``run`` starts rebuild.sh for a service."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.stack = tmp / "stack"
        self.fake = tmp / "fake"
        self.bin = tmp / "bin"
        self.origin = tmp / "origin"
        self.failed = tmp / "failed"
        for d in (self.stack / "triggers", self.stack / "state", self.stack / "env",
                  self.stack / ".reconcile-specs", self.fake, self.bin, self.failed):
            d.mkdir(parents=True)
        (self.stack / ".reconcile").symlink_to(ROOT / "src")
        for name in ("docker", "python3"):
            self._tool(name, _FAKE.replace("@PYTHON@", sys.executable))
        self._tool("sleep", "#!/usr/bin/env bash\nexit 0\n")
        self._tool("curl", "#!/usr/bin/env bash\necho 200\n")
        self.state: dict[str, Any] = {
            "images": {}, "tags": {}, "containers": {}, "on_start": {}, "fail": [],
            "build_sleep": 0, "swap_fails": False, "old_swap": False,
        }

    def _tool(self, name: str, text: str) -> None:
        (self.bin / name).write_text(text)
        (self.bin / name).chmod(0o755)

    # ── the app repo ──
    def git(self, *args: str) -> str:
        env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
               "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com"}
        return subprocess.run(["git", "-C", str(self.origin), *args], env=env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, files: dict[str, str]) -> str:
        if not self.origin.exists():
            self.origin.mkdir()
            self.git("init", "-q", "-b", "main")
        for name, text in files.items():
            path = self.origin / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "change")
        return self.git("rev-parse", "--short=12", "HEAD")

    def checkout(self, rendered: str) -> None:
        """The checkout of an earlier run (without one, the script builds in full)."""
        (path,) = set(re.findall(r'REPO_DIR="\$\{BUILD_DIR\}/(shared/[^"]+)"', rendered))
        (build_dir,) = re.findall(r'^BUILD_DIR="?([^"\n]+)"?$', rendered, re.MULTILINE)
        repo = Path(build_dir.replace("/opt/teststack", str(self.stack))) / path
        repo.parent.mkdir(parents=True)
        self.git("clone", "-q", "--branch", "main", "--single-branch", str(self.origin), str(repo))

    # ── the box ──
    def image(self, image: str, *tags: str, commit: str | None = None) -> str:
        """An image of ``commit`` (None: built before the labels) with these tags."""
        self.state["images"][image] = (
            {"com.bay.commit": commit, "org.opencontainers.image.revision": commit}
            if commit else None
        )
        self.state["tags"].update({t: image for t in tags})
        return image

    def container(self, name: str, image: str) -> None:
        self.state["containers"][name] = {
            "image": image, "id": f"ctr-{image}", "running": "true", "restarting": "false",
            "restarts": 0, "health": "none",
        }

    def swap_spec(self, name: str) -> None:
        """The box had a full deploy: rebuild.sh uses bay_reconcile.swap."""
        (self.stack / ".reconcile-specs" / f"{name}.json").write_text(json.dumps({"name": name}))

    def run(self, rendered: str, name: str, *trigger: str) -> subprocess.CompletedProcess[str]:
        """Run the script. Its records (calls, alerts, ...) are those of this run only."""
        for log in self.fake.glob("*.jsonl"):
            log.unlink()
        (self.fake / "alerts.log").unlink(missing_ok=True)
        text = rendered.replace("/opt/teststack", str(self.stack))
        text = text.replace("/var/lib/bay/failed-commits", str(self.failed))
        text = text.replace("/etc/bay/alert.env", str(self.tmp / "no-alert.env"))
        assert text.count("notify_build() {\n") == 1
        text = text.replace(
            "notify_build() {\n",
            'notify_build() {\n  printf "%s %s\\0" "$1" "$2" >>"${FAKE}/alerts.log"\n',
        )
        script = self.tmp / "rebuild.sh"
        script.write_text(text)
        lines = "\n".join(trigger or ("c-1",)) + "\n"
        (self.stack / "triggers" / f"{name}.trigger").write_text(lines)
        (self.fake / "state.json").write_text(json.dumps(self.state))
        env = {"PATH": f"{self.bin}:{os.environ['PATH']}", "FAKE": str(self.fake),
               "HOME": str(self.tmp), "GIT_CONFIG_GLOBAL": "/dev/null",
               "GIT_CONFIG_NOSYSTEM": "1", "BAY_PUSH_RETRY_DELAYS": "0 0"}
        proc = subprocess.run(["bash", str(script), name], env=env, capture_output=True,
                              text=True, check=False, timeout=90)
        self.state = json.loads((self.fake / "state.json").read_text())
        return proc

    def _lines(self, name: str) -> list[Any]:
        path = self.fake / name
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    @property
    def calls(self) -> list[list[str]]:
        return self._lines("calls.jsonl")

    @property
    def swaps(self) -> list[list[str]]:
        return self._lines("swaps.jsonl")

    @property
    def envs(self) -> list[dict[str, str]]:
        return self._lines("envs.jsonl")

    @property
    def alerts(self) -> list[str]:
        path = self.fake / "alerts.log"
        return path.read_text().split("\0")[:-1] if path.exists() else []

    @property
    def tags(self) -> dict[str, str]:
        return self.state["tags"]

    def breaker(self, name: str) -> dict[str, Any]:
        path = self.stack / "state" / f"{name}.json"
        if not path.exists():
            return {"consecutive_failures": 0, "last_failure": None}
        return json.loads(path.read_text())

    def triggers(self) -> list[str]:
        return sorted(p.name for p in (self.stack / "triggers").iterdir())


@pytest.fixture
def world(tmp_path: Path) -> _World:
    return _World(tmp_path)


def _app(world: _World, *, build: dict[str, Any] | None = None, **over: Any) -> dict[str, Any]:
    """A service that builds on this box from the repo of ``world``."""
    return {
        "build": {"repo": str(world.origin), "branch": "main", **(build or {})},
        "access": "public",
        "domains": ["app.example.com"],
        "ports": {"internal": 8000},
        "health_check_timeout": 20,
        **over,
    }


def _local(services: dict[str, Any], **extra: Any) -> str:
    return _render_rebuild_sh(services, list(services), git_deploy_services=list(services), **extra)


IMAGE_REF = "zot.example.com/acme/app:latest"
IMAGE_REPO = "zot.example.com/acme/app"


def _pull_app(**over: Any) -> dict[str, Any]:
    """A service this box pulls from a registry."""
    return {
        "build": {"repo": "https://github.com/acme/app.git", "branch": "main",
                  "strategy": "remote"},
        "image": IMAGE_REF,
        "access": "public",
        "domains": ["app.example.com"],
        "ports": {"internal": 8000},
        **over,
    }


def _function(rendered: str, name: str) -> str:
    match = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", rendered, re.DOTALL | re.MULTILINE)
    assert match, name
    return match.group(0)


def _out(proc: subprocess.CompletedProcess[str]) -> str:
    return proc.stdout + proc.stderr


@pytest.fixture(scope="module")
def plain_sh() -> str:
    services = {"app": {"build": {"repo": "https://git.example.com/acme/app.git"},
                        "access": "public", "domains": ["app.example.com"],
                        "ports": {"internal": 8000}}}
    return _local(services)


# ── P3-14: restart loops ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("reads", "health", "timeout", "healthy"),
    [
        pytest.param(["true false 0"], "none", 30, True, id="stable"),
        pytest.param(["true false 0"], "healthy", 30, True, id="healthy"),
        # Docker reports Running=true during the back-off of a restart loop.
        pytest.param(["true true 0"], "none", 30, False, id="restarting"),
        pytest.param(["true false 0", "true false 1"], "none", 30, False, id="count-grows"),
        pytest.param(["true false 0", "true false 0", "true false 2"], "healthy", 30, True,
                     id="healthy-before-the-restart"),
        # An old count is not a loop: only what grows since the first read.
        pytest.param(["true false 3"], "none", 30, True, id="old-count"),
        pytest.param(["false false 0"], "none", 30, False, id="exited"),
        # The timeout: slow is tolerated, a restart is not.
        pytest.param(["true false 0"], "starting", 0, True, id="starting-at-timeout"),
        pytest.param(["true false 0", "true false 1"], "starting", 0, False,
                     id="starting-with-restarts-at-timeout"),
        pytest.param(["true false 0", "true true 0"], "starting", 0, False,
                     id="restarting-at-timeout"),
        pytest.param(["true false 0", "true false 1"], "starting", 30, False,
                     id="starting-with-restarts"),
        pytest.param([""], "none", 0, False, id="no-container"),
    ],
)
def test_wait_healthy_sees_a_restart_loop(
    plain_sh: str, tmp_path: Path, reads: list[str], health: str, timeout: int, healthy: bool
) -> None:
    (tmp_path / "reads").write_text("\n".join(reads) + "\n")
    script = f"""set -Eeuo pipefail
cd {str(tmp_path)!r}
_log() {{ echo "$*"; }}
sleep() {{ :; }}
docker() {{
  [[ "$3" == *Health* ]] && {{ echo {health}; return; }}
  [[ "$3" == "{{{{.State.Running}}}} {{{{.State.Restarting}}}} {{{{.RestartCount}}}}" ]] || return 9
  echo x >>n
  local line; line=$(sed -n "$(wc -l <n)p" reads)
  [[ -n "$line" ]] || line=$(tail -n 1 reads)
  [[ -n "$line" ]] || return 1
  echo "$line"
}}
{_function(plain_sh, "_run_state")}
{_function(plain_sh, "_wait_healthy")}
if _wait_healthy app {timeout}; then echo RESULT=0; else echo RESULT=1; fi
"""
    proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, _out(proc)
    assert f"RESULT={0 if healthy else 1}" in proc.stdout, _out(proc)


def test_a_restart_loop_is_rolled_back(world: _World) -> None:
    """The whole run: the new image loops, so the old one comes back and the breaker counts."""
    commit = world.commit({"Dockerfile": "FROM scratch\n"})
    old = world.image("sha256:old", "bay-teststack-app:latest", commit="a" * 12)
    world.container("app", old)
    world.state["on_start"] = {f"sha256:built-{commit}": {"restarting": "true", "restarts": 4}}
    proc = world.run(_local({"app": _app(world)}), "app")
    assert proc.returncode == 1, _out(proc)
    assert "is in a restart loop (4 restarts)" in proc.stdout
    assert world.state["containers"]["app"]["image"] == old
    assert world.breaker("app")["consecutive_failures"] == 1
    assert [a.split()[0] for a in world.alerts if "rolled_back" in a] == ["build.rolled_back"]


# ── P3-15: a rollback does not run the old release ──────────────────────────


class _Client:
    """The calls of one executor pass: names only."""

    def __init__(self, *, live: bool) -> None:
        self.calls: list[str] = []
        self.live = live

    def pull(self, image: str) -> None:
        self.calls.append("pull")

    def run_release(self, spec: ContainerSpec, *, timeout: float) -> tuple[int | None, str]:
        self.calls.append("release")
        return 1, "relation already exists"

    def inspect(self, name: str) -> ContainerState:
        exists = self.live and name == "web"
        return ContainerState(name=name, exists=exists, status="running" if exists else None)

    def create(self, spec: ContainerSpec, *, name_override: str | None = None) -> None:
        self.calls.append("create")
        self.live = True

    def _noop(self, *args: object, **kwargs: object) -> None:
        return None

    start = stop = remove = rename = _noop


@pytest.mark.parametrize("live", [True, False])
@pytest.mark.parametrize("run_release", [True, False])
def test_executor_runs_the_release_only_when_asked(run_release: bool, live: bool) -> None:
    assert ReconcilerConfig().run_release is True  # every other caller keeps it
    spec = ContainerSpec(name="web", image="app/web:latest", type="service", config_hash="h",
                         release="bin/migrate")
    action = Recreate(spec, "swap") if live else Create(spec)
    client = _Client(live=live)
    report = execute(Plan((action,)), client, config=ReconcilerConfig(run_release=run_release))  # type: ignore[arg-type]
    if run_release:
        assert not report.ok and client.calls == ["pull", "release"]
    else:
        assert report.ok and client.calls == ["pull", "create"]


@pytest.mark.parametrize("flags", [[], ["--skip-release"]])
def test_swap_cli_maps_the_flag(
    flags: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bay_reconcile.sdk_client as sdk

    client = _Client(live=True)
    monkeypatch.setattr(sdk, "SdkDockerClient", lambda **kw: client)
    spec = tmp_path / "web.json"
    spec.write_text(json.dumps({"name": "web", "image": "x", "type": "service",
                                "config_hash": "h", "release": "bin/migrate"}))
    code = swapmod.main([str(spec), "--image", "app/web:latest", *flags])
    assert code == (0 if flags else 1)
    assert ("release" in client.calls) is not bool(flags)


@pytest.mark.parametrize("path", ["local", "pull"])
def test_only_the_rollback_swap_skips_the_release(world: _World, path: str) -> None:
    if path == "local":
        commit = world.commit({"Dockerfile": "FROM scratch\n"})
        bad = f"sha256:built-{commit}"
        old = world.image("sha256:old", "bay-teststack-app:latest", commit="a" * 12)
        rendered, trigger = _local({"app": _app(world, release="bin/migrate")}), ("c-1",)
    else:
        bad = world.image("sha256:new", IMAGE_REF, commit="b" * 12)
        old = world.image("sha256:old", commit="a" * 12)
        rendered = _render_rebuild_sh({"app": _pull_app(release="bin/migrate")}, ["app"])
        trigger = ("c-1", "pull", "b" * 12)
    world.container("app", old)
    world.swap_spec("app")
    world.state["on_start"] = {bad: {"restarting": "true"}}
    proc = world.run(rendered, "app", *trigger)
    assert proc.returncode == 1, _out(proc)
    deploy, rollback = world.swaps
    assert "--skip-release" not in deploy
    assert rollback[-1] == "--skip-release"
    assert world.state["containers"]["app"]["image"] == old
    assert "Rolled back to previous" in "".join(world.alerts)


def test_a_rollback_on_an_older_package_leaves_the_flag_out(world: _World) -> None:
    """`bay deploy --tags git_deploy` ships only the script: an unknown flag would fail."""
    commit = world.commit({"Dockerfile": "FROM scratch\n"})
    world.container("app", world.image("sha256:old", "bay-teststack-app:latest", commit="a" * 12))
    world.swap_spec("app")
    world.state.update(old_swap=True,
                       on_start={f"sha256:built-{commit}": {"restarting": "true"}})
    proc = world.run(_local({"app": _app(world, release="bin/migrate")}), "app")
    assert proc.returncode == 1, _out(proc)
    assert len(world.swaps) == 2 and all("--skip-release" not in s for s in world.swaps)
    assert "has no --skip-release" in proc.stdout
    assert world.state["containers"]["app"]["image"] == "sha256:old"


# ── P3-16: labels are shell words ───────────────────────────────────────────


@pytest.mark.parametrize("path", ["local", "pull"])
@pytest.mark.parametrize(
    "realm", ["Bob's area", "x'; touch {marker}; '", "$(touch {marker})", "`id` \"q\" \\ a"]
)
def test_a_label_value_reaches_docker_unchanged(
    world: _World, realm: str, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # _render_rebuild_sh renders with Watchtower off: put its labels in here.
    watchtower = bay_watchtower_labels("auto", True)
    monkeypatch.setattr(test_rebuild_config, "bay_watchtower_labels", lambda *_: watchtower)
    marker = world.tmp / "pwned"
    realm = realm.replace("{marker}", str(marker))
    auth = {"middleware": {"basic_auth": {"users": ["bob:$2y$05$abc"], "realm": realm}}}
    if path == "local":
        world.commit({"Dockerfile": "FROM scratch\n"})
        svc = _app(world, **auth)
        proc = world.run(_local({"app": svc}), "app")
    else:
        world.image("sha256:new", IMAGE_REF, commit="b" * 12)
        svc = _pull_app(**auth)
        proc = world.run(_render_rebuild_sh({"app": svc}, ["app"]), "app", "c-1", "pull", "b" * 12)
    assert proc.returncode == 0, _out(proc)
    assert not marker.exists()
    (run,) = [c for c in world.calls if c[0] == "run"]
    labels = [run[i + 1] for i, a in enumerate(run) if a == "-l"]
    assert f"traefik.http.middlewares.app-basicauth.basicauth.realm={realm}" in labels, labels
    # Every label the filter gives, one shell word each.
    want = {**bay_traefik_labels(svc, "app", {"traefik_docker_network": "services"}), **watchtower}
    assert {f"{k}={v}" for k, v in want.items()} <= set(labels)


def test_every_label_site_is_quoted() -> None:
    """Both docker run blocks, the Traefik and the Watchtower labels."""
    text = (TEMPLATE_DIR / "rebuild.sh.j2").read_text()
    assert text.count("-l {{ (k ~ '=' ~ v) | quote }} \\") == 4
    assert "'{{ k }}" not in text


@pytest.mark.parametrize("name", ["render_rebuild_script.yml", "systemd.yml"])
def test_a_broken_render_never_replaces_the_script(name: str) -> None:
    def walk(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [t for item in tasks for t in [item, *walk(item.get("block", []))]]

    (task,) = [t for t in walk(yaml.safe_load((TASKS / name).read_text()))
               if t.get("ansible.builtin.template", {}).get("src") == "rebuild.sh.j2"]
    assert task["ansible.builtin.template"]["validate"] == "bash -n %s"


# ── P3-17a: `$` in the env file ─────────────────────────────────────────────

_SECRETS = {"A": "a$b", "B": "a$$b", "C": "$2b$12$x", "D": "plain", "E": "$$$"}


@pytest.mark.parametrize("path", ["local", "pull"])
def test_docker_run_gets_the_values_as_they_are(world: _World, path: str) -> None:
    """The release one-shot and the fallback `docker run`. env.j2 keeps doubling `$`."""
    more = {"release": ["bin/migrate"], "env": {"clear": {"A": "1"}}}
    text = "".join(f"{k}={bay_env_value(v)}\n" for k, v in _SECRETS.items())
    assert "A=a$$b\n" in text
    (world.stack / "env" / "app.env").write_text(text)
    if path == "local":
        world.commit({"Dockerfile": "FROM scratch\n"})
        proc = world.run(_local({"app": _app(world, **more)}), "app")
    else:
        world.image("sha256:new", IMAGE_REF, commit="b" * 12)
        rendered = _render_rebuild_sh({"app": _pull_app(**more)}, ["app"])
        proc = world.run(rendered, "app", "c-1", "pull", "b" * 12)
    assert proc.returncode == 0, _out(proc)
    want = "".join(f"{k}={v}\n" for k, v in _SECRETS.items())
    assert [e["text"] for e in world.envs] == [want, want]
    # A pipe, never a second file with the secrets.
    assert all(e["file"].startswith("/dev/fd/") for e in world.envs)


def test_a_missing_env_file_keeps_the_old_container(world: _World) -> None:
    """A pipe from a missing file is an empty env, not an error, so the script asks first."""
    world.commit({"Dockerfile": "FROM scratch\n"})
    world.container("app", world.image("sha256:old", "bay-teststack-app:latest", commit="a" * 12))
    rendered = _local({"app": _app(world, env={"clear": {"A": "1"}}, release="bin/migrate")})
    proc = world.run(rendered, "app")
    assert proc.returncode == 1, _out(proc)
    assert "Env file missing for app" in proc.stdout
    assert not [c for c in world.calls if c[0] in ("run", "stop", "rm")]
    assert world.state["containers"]["app"]["image"] == "sha256:old"
    assert world.tags["bay-teststack-app:latest"] == "sha256:old"
    assert world.breaker("app")["last_failure"]["stage"] == "Env file"


# ── P3-27: `:latest` after a failed swap ────────────────────────────────────


@pytest.mark.parametrize("case", ["same-commit", "new-commit", "first-build"])
def test_a_failed_swap_puts_latest_back(world: _World, case: str) -> None:
    repo = "bay-teststack-app"
    commit = world.commit({"Dockerfile": "FROM scratch\n"})
    if case == "same-commit":
        # A rebuild of the running commit: :previous is the build before it.
        live = world.image("sha256:live", f"{repo}:latest", f"{repo}:{commit}", commit=commit)
        world.image("sha256:older", f"{repo}:previous", commit="a" * 12)
        world.container("app", live)
    elif case == "new-commit":
        live = world.image("sha256:live", f"{repo}:latest", commit="a" * 12)
        world.image("sha256:older", f"{repo}:previous", commit="9" * 12)
        world.container("app", live)
    world.swap_spec("app")
    world.state["swap_fails"] = True
    proc = world.run(_local({"app": _app(world)}), "app")
    assert proc.returncode == 1, _out(proc)
    assert world.breaker("app")["last_failure"]["stage"] == "Container swap"
    if case == "first-build":
        assert f"{repo}:previous" not in world.tags
        return
    assert world.tags[f"{repo}:latest"] == live
    assert world.tags[f"{repo}:previous"] == ("sha256:older" if case == "same-commit" else live)


# ── P3-28: the aliases of a shared build ────────────────────────────────────

_TOML = 'name = "web"\nfleet = "demo"\nport = 3000\n'


def _group(world: _World, **build: Any) -> dict[str, Any]:
    """`web` builds. `worker` shares it. `cron` has the same build but its own `watch`."""
    own = {"bay_toml_path": "bay.toml",
           "bay_toml_hash": tomlhash.canonical_hash(_TOML.encode()),
           "bay_build_hash": tomlhash.section_hash(_TOML.encode(), "build"), **build}
    other = {**own, "paths": {"include": ["cron/**"]}}
    return {
        "web": _app(world, build=own),
        "worker": _app(world, build={**own, "shared_from": "web"}, domains=["w.example.com"]),
        "cron": _app(world, build=other, domains=["c.example.com"]),
    }


_WEB, _WORKER, _CRON = (f"bay-teststack-{n}" for n in ("web", "worker", "cron"))


def _shared_world(world: _World) -> str:
    """The first commit is built and runs, for all three. Returns it."""
    first = world.commit({"Dockerfile": "FROM scratch\n", "bay.toml": _TOML, "web/a": "1"})
    image = world.image("sha256:first", commit=first)
    for repo in (_WEB, _WORKER, _CRON):
        world.tags.update({f"{repo}:latest": image, f"{repo}:{first}": image})
    for name in ("web", "worker", "cron"):
        world.container(name, image)
    world.checkout(_local(_group(world)))
    return first


def _assert_only_tagged(world: _World) -> None:
    for repo in (_WEB, _WORKER, _CRON):
        assert world.tags[f"{repo}:latest"] == "sha256:first"
    assert not [c for c in world.calls if c[0] in ("run", "create", "stop", "rm")]
    assert world.triggers() == [], "no alias trigger: nothing was deployed"


def test_a_held_build_tags_every_alias(world: _World) -> None:
    _shared_world(world)
    pushed = world.commit({"web/a": "2"})
    proc = world.run(_local(_group(world, track="pin")), "web")
    assert proc.returncode == 0, _out(proc)
    assert "HOLD web" in proc.stdout
    # A real build of this commit: it is the image of `cron` too.
    for repo in (_WEB, _WORKER, _CRON):
        assert world.tags[f"{repo}:{pushed}"] == f"sha256:built-{pushed}"
    _assert_only_tagged(world)
    assert [a.split()[0] for a in world.alerts] == ["build.held"]


@pytest.mark.parametrize("kind", ["config-only", "no-input-change"])
def test_a_tag_only_push_tags_the_aliases_with_the_same_inputs(world: _World, kind: str) -> None:
    _shared_world(world)
    services = _group(world, paths={"include": ["web/**"]})
    if kind == "config-only":
        pushed = world.commit({"bay.toml": _TOML.replace("3000", "3001")})
        proc = world.run(_local(services), "web")
    else:
        pushed = world.commit({"cron/job": "2"})
        proc = world.run(_local(services), "web", "c-1", "no_input_change")
    assert proc.returncode == 0, _out(proc)
    assert f"{kind} push {pushed}" in proc.stdout
    assert world.tags[f"{_WEB}:{pushed}"] == "sha256:first"
    assert world.tags[f"{_WORKER}:{pushed}"] == "sha256:first"
    # `cron` watches other files. This push may be code for it, so the image of
    # the commit before must not get the pushed commit's tag.
    assert f"{_CRON}:{pushed}" not in world.tags
    _assert_only_tagged(world)
    assert world.alerts == []


def test_an_alias_keeps_the_tag_of_its_own_build(world: _World) -> None:
    _shared_world(world)
    pushed = world.commit({"web/a": "2"})
    own = world.image("sha256:own", f"{_WORKER}:{pushed}", commit=pushed)
    proc = world.run(_local(_group(world, track="pin")), "web")
    assert proc.returncode == 0, _out(proc)
    assert world.tags[f"{_WORKER}:{pushed}"] == own


@pytest.mark.parametrize("kind", ["held", "config-only"])
def test_a_failed_alias_tag_is_a_failed_push(world: _World, kind: str) -> None:
    _shared_world(world)
    if kind == "held":
        world.commit({"web/a": "2"})
    else:
        world.commit({"bay.toml": _TOML.replace("3000", "3001")})
    world.state["fail"] = [rf"^tag \S+ {_WORKER}:"]
    services = _group(world, **({"track": "pin"} if kind == "held" else {}))
    proc = world.run(_local(services), "web")
    assert proc.returncode == 1, _out(proc)
    state = world.breaker("web")
    assert state["consecutive_failures"] == 1
    assert state["last_failure"]["stage"] == ("Alias tag" if kind == "held" else "Config-only tag")
    assert _WORKER in state["last_failure"]["reason"]
    assert [a.split()[0] for a in world.alerts] == ["build.failed"]


def test_only_a_local_primary_has_aliases(world: _World) -> None:
    services = _group(world)
    config = r"ALIAS_IMAGES(?:_SAME_INPUTS)?=\(.*\)"
    assert re.findall(config, _local(services)) == [
        f'ALIAS_IMAGES=("{_WORKER}" "{_CRON}")', f'ALIAS_IMAGES_SAME_INPUTS=("{_WORKER}")',
        *["ALIAS_IMAGES=()", "ALIAS_IMAGES_SAME_INPUTS=()"] * 2,
    ]
    for svc in services.values():
        svc["build"]["strategy"] = "remote"
        svc["image"] = IMAGE_REF
    assert set(re.findall(config, _local(services))) == {
        "ALIAS_IMAGES=()", "ALIAS_IMAGES_SAME_INPUTS=()"
    }


# ── P3-29: the commit tag of a pulled image ─────────────────────────────────

_REV, _NEWER = "abc123def456", "fedcba987654"


@pytest.mark.parametrize(
    ("label", "announced", "tagged"),
    [
        pytest.param(_REV, _REV, True, id="equal"),
        pytest.param(None, _REV, True, id="no-label"),
        pytest.param(_REV, _REV + "0" * 28, True, id="short-label-long-trigger"),
        pytest.param(_REV + "0" * 28, _REV, True, id="long-label-short-trigger"),
        pytest.param(_NEWER, _REV, False, id="another-commit"),
    ],
)
def test_a_pulled_image_gets_only_its_own_commit_tag(
    world: _World, label: str | None, announced: str, tagged: bool
) -> None:
    world.image("sha256:new", IMAGE_REF, commit=label)
    world.container("app", world.image("sha256:old", commit="a" * 12))
    proc = world.run(_render_rebuild_sh({"app": _pull_app()}, ["app"]), "app",
                     "c-1", "pull", announced)
    assert (f"{IMAGE_REPO}:{announced}" in world.tags) is tagged, _out(proc)
    if label in (None, announced):
        assert proc.returncode == 0, _out(proc)
    if not tagged:
        assert f"holds {_NEWER}, not the announced {_REV}" in proc.stdout
        # As before: the container does not run the announced commit.
        assert proc.returncode == 1
        assert world.breaker("app")["last_failure"]["stage"] == "Revision check"


def test_a_failed_swap_of_another_commit_marks_no_commit_failed(world: _World) -> None:
    world.image("sha256:new", IMAGE_REF, commit=_NEWER)
    world.container("app", world.image("sha256:old", commit="a" * 12))
    world.swap_spec("app")
    world.state["swap_fails"] = True
    proc = world.run(_render_rebuild_sh({"app": _pull_app()}, ["app"]), "app", "c-1", "pull", _REV)
    assert proc.returncode == 1, _out(proc)
    assert list(world.failed.iterdir()) == []


def test_an_old_signal_does_not_rename_the_running_commit(world: _World) -> None:
    """The box already runs the newer image: the receipt names that commit."""
    world.container("app", world.image("sha256:new", IMAGE_REF, commit=_NEWER))
    rendered = _render_rebuild_sh({"app": _pull_app()}, ["app"])
    stamp = _function(rendered, "_stamp_receipt")
    rendered = rendered.replace(stamp, '_stamp_receipt() { echo "STAMP $*"; }\n')
    proc = world.run(rendered, "app", "c-1", "pull", _REV)
    assert proc.returncode == 0, _out(proc)
    assert f"already runs this image (new as {_NEWER}); container left alone" in proc.stdout
    assert f"STAMP app {_NEWER} {IMAGE_REF}\n" in proc.stdout
    assert f"{IMAGE_REPO}:{_REV}" not in world.tags


# ── P3-30: failures inside functions ────────────────────────────────────────


@pytest.mark.parametrize(
    "refused",
    [
        pytest.param(r"^run -d ", id="docker-run"),
        pytest.param(r"^tag \S+ bay-teststack-app:latest$", id="docker-tag"),
    ],
)
def test_a_failure_in_a_function_is_reported_once(world: _World, refused: str) -> None:
    world.commit({"Dockerfile": "FROM scratch\n"})
    world.state["fail"] = [refused]
    proc = world.run(_local({"app": _app(world)}), "app")
    assert proc.returncode == 1, _out(proc)
    state = world.breaker("app")
    assert state["consecutive_failures"] == 1
    assert state["last_failure"]["stage"] == "Webhook deploy"
    assert [a.split()[0] for a in world.alerts] == ["build.failed"]


def _trap(plain_sh: str, tmp_path: Path, body: str) -> subprocess.CompletedProcess[str]:
    """``body`` under the script's own `set` line and ERR trap. Records go to stderr:
    a command substitution would swallow them on stdout."""
    options = re.search(r"^set -\S+ pipefail$", plain_sh, re.MULTILINE)
    assert options and options[0] == "set -Eeuo pipefail"
    script = "\n".join([
        options[0], 'SHA=""', '_record_failure() { echo "RECORD $2" >&2; }',
        _function(plain_sh, "_deploy_failed"), "trap '_deploy_failed' ERR", body, "echo END",
    ])
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=tmp_path)


@pytest.mark.parametrize(
    "body",
    [
        "x=$(false; echo ok)",
        "f() { false; echo ok; }; x=$(f || true)",
        "x=$(false | cat || true)",
        "f() { local v; v=$(false || true); }; f",
        "f() { return 1; }; if f; then :; fi; f || true",
        "( false; : ) & wait $! || true",
        "read -r x <<<\"$(false; echo a)\"",
    ],
)
def test_a_tolerated_failure_in_a_subshell_is_no_record(
    plain_sh: str, tmp_path: Path, body: str
) -> None:
    proc = _trap(plain_sh, tmp_path, body)
    assert "RECORD" not in proc.stderr, _out(proc)
    assert proc.returncode == 0 and "END" in proc.stdout, _out(proc)


@pytest.mark.parametrize(
    "body",
    [
        "false",
        "f() { false; }; f",
        "f() { g; }; g() { false; }; f",
        "f() { false || return 3; }; f",
        "x=$(exit 4)",
        "f() { local x; x=$(false); }; f",
        "true | false",
    ],
)
def test_a_real_failure_is_one_record(plain_sh: str, tmp_path: Path, body: str) -> None:
    proc = _trap(plain_sh, tmp_path, body)
    assert (proc.stdout, proc.stderr) == ("", "RECORD Webhook deploy\n"), _out(proc)
    assert proc.returncode != 0


def test_a_state_file_that_cannot_be_written_still_ends_the_run(world: _World) -> None:
    """_record_failure fails inside its own trap: the run ends, it does not loop."""
    world.commit({"Dockerfile": "FROM scratch\n"})
    (world.stack / "state" / "app.json.tmp").mkdir()
    world.state["fail"] = [r"^run -d "]
    assert world.run(_local({"app": _app(world)}), "app").returncode != 0


# ── P3-31: the time limits ──────────────────────────────────────────────────


def _unit(name: str, **over: Any) -> str:
    env = make_ansible_env(TEMPLATE_DIR)
    context = {
        "ansible_managed": "test", "app_user": "bay", "stack_dir": "/opt/teststack",
        "stack_name": "teststack", "git_deploy_build_timeout": 1200,
        "git_deploy_build_mem_limit": "2g", "docker_monitor_alert_header": "",
        "inventory_hostname": "box-1", **over,
    }
    return env.get_template(name).render(**context)


def test_the_unit_allows_the_lock_wait_and_the_build() -> None:
    defaults = yaml.safe_load((ROOT / "roles/git_deploy/defaults/main.yml").read_text())
    keys = ("git_deploy_build_timeout", "git_deploy_build_lock_timeout")
    unit = _unit("bay-build@.service.j2", **{k: defaults[k] for k in keys})
    assert re.findall(r"^TimeoutStartSec=(.*)$", unit, re.MULTILINE) == ["4800"]
    # Values from an inventory can be strings: a sum, never "600900".
    unit = _unit("bay-build@.service.j2", git_deploy_build_timeout="600",
                 git_deploy_build_lock_timeout="900")
    assert "\nTimeoutStartSec=1500\n" in unit


def test_the_kill_alert_names_the_limit_of_the_unit(tmp_path: Path) -> None:
    script = _unit("build-alert.sh.j2", git_deploy_build_lock_timeout=900,
                   stack_dir=str(tmp_path))
    script = script.replace("bay_notify build.killed", "printf '%s' >&2")
    (tmp_path / "systemctl").write_text("#!/usr/bin/env bash\necho timeout\n")
    (tmp_path / "systemctl").chmod(0o755)
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "HOME": str(tmp_path)}
    proc = subprocess.run(["bash", "-c", script, "x", "app"], env=env, capture_output=True,
                          text=True)
    assert proc.returncode == 0, _out(proc)
    assert "2100s (build 1200s + lock wait 900s)" in proc.stderr


def test_a_build_that_is_too_long_ends_with_one_alert(world: _World) -> None:
    """Three attempts are allowed for a push error, but a timeout is not tried again."""
    world.commit({"Dockerfile": "FROM scratch\n"})
    world.state["build_sleep"] = 30
    rendered = _local({"app": _app(world)})
    assert rendered.count("timeout --kill-after=30 1200 docker buildx build") == 2
    assert "BUILD_TIMEOUT=1200\n" in rendered
    rendered = rendered.replace("--kill-after=30 1200 ", "--kill-after=30 1 ")
    rendered = rendered.replace("BUILD_TIMEOUT=1200\n", "BUILD_TIMEOUT=1\n")
    proc = world.run(rendered, "app")
    assert proc.returncode == 1, _out(proc)
    assert len([c for c in world.calls if c[:2] == ["buildx", "build"]]) == 1
    (alert,) = world.alerts
    assert alert.startswith("build.failed ") and "timed out after 1s" in alert
    state = world.breaker("app")
    assert (state["consecutive_failures"], state["last_failure"]["stage"]) == (1, "Build")


@pytest.mark.parametrize(
    ("rc", "limit", "timed_out"),
    [(124, 60, True), (1, 60, False), (137, 0, True), (137, 60, False)],
)
def test_what_counts_as_a_build_timeout(
    plain_sh: str, rc: int, limit: int, timed_out: bool
) -> None:
    """137 is a KILL: from `timeout` at the limit, from the OOM killer before it. A
    timeout on the remote builder does not start the build again on the local one."""
    script = f"""set -Eeuo pipefail
SERVICE=app LOCAL_BUILDER=local REMOTE_BUILDER=remote BAY_PUSH_RETRY_DELAYS="" BUILD_TIMED_OUT=""
BAY_PUSH_RETRY_PATTERN=x BUILD_TIMEOUT={limit}
_log() {{ :; }}
notify_build() {{ :; }}
_select_builder() {{ [[ -e tried ]] && echo local || echo remote; }}
build() {{ echo "BUILD $1"; : >tried; return {rc}; }}
{_function(plain_sh, "_build_with_push_retry")}
{_function(plain_sh, "_build_with_fallback")}
cd "$(mktemp -d)"
_build_with_fallback build || echo "FAILED timed_out=${{BUILD_TIMED_OUT}}"
"""
    proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    builds = [x for x in proc.stdout.splitlines() if x.startswith("BUILD")]
    assert builds == (["BUILD remote"] if timed_out else ["BUILD remote", "BUILD local"])
    assert f"FAILED timed_out={'1' if timed_out else ''}\n" in proc.stdout, _out(proc)


# ── the whole script ────────────────────────────────────────────────────────


@pytest.mark.parametrize("path", ["local", "pull"])
def test_a_good_push_still_deploys(world: _World, path: str) -> None:
    if path == "local":
        commit = world.commit({"Dockerfile": "FROM scratch\n"})
        proc = world.run(_local({"app": _app(world)}), "app")
        image = f"sha256:built-{commit}"
    else:
        image = world.image("sha256:new", IMAGE_REF, commit=_REV)
        proc = world.run(_render_rebuild_sh({"app": _pull_app()}, ["app"]), "app",
                         "c-1", "pull", _REV)
    assert proc.returncode == 0, _out(proc)
    assert world.state["containers"]["app"]["image"] == image
    assert world.breaker("app")["consecutive_failures"] == 0
    (alert,) = world.alerts
    assert alert.startswith("deploy.")
