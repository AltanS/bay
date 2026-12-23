"""Build tasks, webhook receiver, alerts and platform roles.

Regression tests for one audit wave: the receiver must not lose a push or an
alert, the deploy build must not fight a webhook build, and a run that fails
must not leave a role half applied.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import urllib.error
from http.server import ThreadingHTTPServer
from pathlib import Path

import jinja2
import pytest
import yaml
from helpers import make_ansible_env, run_role_tasks

ROOT = Path(__file__).resolve().parent.parent
ROLES = ROOT / "roles"
GIT_DEPLOY = ROLES / "git_deploy"

sys.path.insert(0, str(GIT_DEPLOY / "files" / "webhook"))

import app as webhook  # noqa: E402

_SECRET = "testsecret"


def _walk(tasks):
    for task in tasks or []:
        yield task
        for key in ("block", "rescue", "always"):
            yield from _walk(task.get(key))


def _tasks(role: str, name: str = "main.yml"):
    return yaml.safe_load((ROLES / role / "tasks" / name).read_text())


def _task(role: str, task_name: str, file: str = "main.yml") -> dict:
    found = [t for t in _walk(_tasks(role, file)) if t.get("name", "").endswith(task_name)]
    assert len(found) == 1, (role, file, task_name, [t.get("name") for t in found])
    return found[0]


def _exe(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(0o755)


def _no_become(task: dict) -> dict:
    task.pop("become", None)
    task.pop("become_user", None)
    return task


# ── Receiver harness ────────────────────────────────────────────────────────


@pytest.fixture()
def receiver(tmp_path, monkeypatch):
    triggers = tmp_path / "triggers"
    alerts: list[str] = []
    monkeypatch.setattr(webhook, "WEBHOOK_SECRET", _SECRET)
    monkeypatch.setattr(webhook, "TRIGGER_DIR", triggers)
    monkeypatch.setattr(webhook, "LOCAL_REGION", "")
    monkeypatch.setattr(webhook, "IS_BUILD_SERVER", False)
    monkeypatch.setattr(webhook, "send_alert", lambda _id, message: alerts.append(message))
    monkeypatch.setattr(webhook, "SERVICE_CONFIG", {
        "alpha": {"branch": "main", "siblings": []},
        "beta": {"branch": "main"},
    })
    monkeypatch.setattr(webhook, "IMAGE_MAP", {"reg/img:tag": ["alpha"]})
    webhook._delivery_seen.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), webhook.WebhookHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def post(path: str, payload: dict, headers: dict | None = None):
        body = json.dumps(payload).encode()
        sig = "sha256=" + hmac.new(_SECRET.encode(), body, hashlib.sha256).hexdigest()
        conn = http.client.HTTPConnection(*server.server_address, timeout=10)
        try:
            conn.request("POST", path, body=body,
                         headers={"X-Hub-Signature-256": sig, **(headers or {})})
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, json.loads(raw) if raw.startswith(b"{") else {}
        except (http.client.HTTPException, ConnectionError):
            return 0, {}  # the handler raised: no response
        finally:
            conn.close()

    yield post, triggers, alerts
    server.shutdown()
    server.server_close()


def _push(message: str = "a change") -> dict:
    return {
        "ref": "refs/heads/main",
        "commits": [{"modified": ["app.py"]}],
        "head_commit": {"id": "a" * 40, "message": message},
        "pusher": {"name": "dev<1>"},
        "repository": {"full_name": "org/re&po"},
    }


def _trigger(triggers: Path, service: str = "alpha") -> list[str]:
    return (triggers / f"{service}.trigger").read_text().split("\n")


def _pull(post, revision: str):
    return post("/webhook/pull-image", {"image": "reg/img:tag", "revision": revision})


# ── P3-32: escape untrusted text ────────────────────────────────────────────


def test_push_alert_escapes_payload_text(receiver):
    post, _, alerts = receiver
    assert post("/webhook/alpha", _push("fix: a < b & c"))[0] == 200
    message = alerts[0]
    assert "fix: a &lt; b &amp; c" in message
    assert "dev&lt;1&gt;" in message and "org/re&amp;po" in message
    assert set(re.findall(r"<[^>]*>", message)) <= {"<b>", "</b>", "<code>", "</code>"}


def test_fanout_failure_alert_escapes_the_error(receiver, monkeypatch):
    post, _, alerts = receiver
    monkeypatch.setattr(webhook, "LOCAL_REGION", "eu")
    monkeypatch.setattr(webhook, "SERVICE_CONFIG", {
        "alpha": {"branch": "main", "regions": ["us"], "peer_urls": {"us": "http://peer<&>"}},
    })
    real = webhook.urllib.request.urlopen

    def fail(*_a, **_k):
        raise urllib.error.URLError("refused")

    monkeypatch.setattr(webhook.urllib.request, "urlopen", fail)
    try:
        status, body = post("/webhook/alpha", _push())
    finally:
        monkeypatch.setattr(webhook.urllib.request, "urlopen", real)
    assert status == 200 and body["status"] == "forward_failed"
    assert "&lt;urlopen error refused&gt;" in alerts[-1]
    assert "http://peer&lt;&amp;&gt;" in alerts[-1]


# ── P3-33: "Redeliver" works after a failure ────────────────────────────────


def test_a_failed_trigger_write_can_be_redelivered(receiver, monkeypatch):
    post, triggers, _ = receiver
    real = webhook._write_trigger
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("disk full")
        return real(*args, **kwargs)

    monkeypatch.setattr(webhook, "_write_trigger", flaky)
    headers = {"X-GitHub-Delivery": "d1"}
    assert post("/webhook/alpha", _push(), headers)[0] == 0
    assert post("/webhook/alpha", _push(), headers)[1]["status"] == "triggered"
    assert (triggers / "alpha.trigger").exists()
    assert post("/webhook/alpha", _push(), headers)[1]["status"] == "duplicate"


def test_a_failed_forward_can_be_redelivered(receiver, monkeypatch):
    post, _, _ = receiver
    monkeypatch.setattr(webhook, "LOCAL_REGION", "eu")
    monkeypatch.setattr(webhook, "SERVICE_CONFIG", {
        "alpha": {"branch": "main", "regions": ["us"],
                  "peer_urls": {"us": "http://127.0.0.1:1"}},
    })
    headers = {"X-GitHub-Delivery": "d2"}
    for _ in range(2):
        assert post("/webhook/alpha", _push(), headers)[1]["status"] == "forward_failed"


def test_a_failed_sibling_can_be_redelivered(receiver, monkeypatch):
    post, triggers, _ = receiver
    monkeypatch.setattr(webhook, "SERVICE_CONFIG", {
        "alpha": {"branch": "main", "siblings": ["beta"]},
        "beta": {"branch": "main"},
    })
    real = webhook._write_trigger
    state = {"fail": True}

    def flaky(service, *args, **kwargs):
        if service == "beta" and state["fail"]:
            raise OSError("disk full")
        return real(service, *args, **kwargs)

    monkeypatch.setattr(webhook, "_write_trigger", flaky)
    headers = {"X-GitHub-Delivery": "d3"}
    first = post("/webhook/alpha", _push(), headers)[1]
    assert first["siblings"]["beta"]["status"] == "error"
    state["fail"] = False
    again = post("/webhook/alpha", _push(), headers)[1]
    assert again["siblings"]["beta"]["status"] == "triggered"
    assert (triggers / "beta.trigger").exists()


def test_parallel_equal_deliveries_give_one_trigger(receiver):
    post, triggers, _ = receiver
    results: list[str] = []
    threads = [
        threading.Thread(target=lambda: results.append(
            post("/webhook/alpha", _push(), {"X-GitHub-Delivery": "d4"})[1]["status"]))
        for _ in range(6)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == ["duplicate"] * 5 + ["triggered"]
    assert [p.name for p in triggers.iterdir()] == ["alpha.trigger"]


# ── P3-34: a pull signal never replaces a waiting push ──────────────────────


def test_push_then_pull_keeps_the_push(receiver):
    post, triggers, _ = receiver
    post("/webhook/alpha", _push())
    before = _trigger(triggers)
    status, body = _pull(post, "b" * 12)
    assert status == 200 and body["services"] == [] and body["push_waiting"] == ["alpha"]
    assert _trigger(triggers) == before
    status, body = post("/webhook/alpha", {}, {"X-Bay-Pull-Signal": "1"})
    assert status == 200 and body["status"] == "push_waiting"
    assert _trigger(triggers) == before


def test_pull_then_push_gives_the_push(receiver):
    post, triggers, _ = receiver
    _pull(post, "b" * 12)
    post("/webhook/alpha", _push())
    assert _trigger(triggers)[1] == ""


def test_pull_then_pull_keeps_the_newer_revision(receiver):
    post, triggers, _ = receiver
    _pull(post, "b" * 12)
    _pull(post, "c" * 12)
    assert _trigger(triggers)[1:3] == ["pull", "c" * 12]
    assert [p.name for p in triggers.iterdir()] == ["alpha.trigger"], "no temp file stays"


def test_a_pull_replaces_a_waiting_tag_only_trigger(receiver):
    """A tag-only run recreates nothing, so keeping it would drop the pull."""
    post, triggers, _ = receiver
    triggers.mkdir(parents=True, exist_ok=True)
    (triggers / "alpha.trigger").write_text("id\nno_input_change")
    _pull(post, "b" * 12)
    assert _trigger(triggers)[1] == "pull"


def test_the_trigger_is_complete_when_it_appears(tmp_path, monkeypatch):
    monkeypatch.setattr(webhook, "TRIGGER_DIR", tmp_path)
    seen: list[tuple[str, str]] = []
    real_replace, real_link = os.replace, os.link

    def spy(real):
        def go(src, dst):
            seen.append((Path(src).name, Path(src).read_text()))
            real(src, dst)
        return go

    monkeypatch.setattr(webhook.os, "replace", spy(real_replace))
    monkeypatch.setattr(webhook.os, "link", spy(real_link))
    webhook._write_trigger("alpha", "one\npull", replace=False)
    webhook._write_trigger("alpha", "two\n")
    assert [text for _, text in seen] == ["one\npull", "two\n"]
    assert not any(name.endswith(".trigger") for name, _ in seen)
    assert [p.name for p in tmp_path.iterdir()] == ["alpha.trigger"]


# ── P3-35: pull-only services on the build server ───────────────────────────


@pytest.mark.parametrize("file", ["main.yml", "render_image_map.yml"])
def test_build_server_lists_a_pull_only_consumer_once(file):
    tasks = [
        t for t in _walk(_tasks("git_deploy", file))
        if "git_deploy_rebuild_services" in (t.get("ansible.builtin.set_fact") or {})
        and "build server" in t["name"]
    ]
    assert len(tasks) == 1
    expr = tasks[0]["ansible.builtin.set_fact"]["git_deploy_rebuild_services"]
    env = jinja2.Environment()
    env.filters["unique"] = lambda items: list(dict.fromkeys(items))
    rendered = env.from_string(expr).render(
        git_deploy_services=["web"],
        _global_remote_build_services=["api"],
        git_deploy_pull_only_services=["worker", "api"],
    )
    assert yaml.safe_load(rendered) == ["web", "api", "worker"]


# ── P3-37: fetch and reset under rebuild.sh's repo lock ─────────────────────


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, text: str) -> str:
    (repo / "file").write_text(text)
    _git(repo, "add", "file")
    _git(repo, "commit", "-qm", text)
    return _git(repo, "rev-parse", "HEAD")


def test_deploy_update_survives_a_rewritten_branch(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    _commit(origin, "one")
    _commit(origin, "two")
    build = tmp_path / "builds"
    repo = build / "shared" / "slug" / "repo"
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True)
    _git(origin, "reset", "-q", "--hard", "HEAD~1")
    head = _commit(origin, "rewritten")

    proc = run_role_tasks(
        tmp_path, GIT_DEPLOY / "tasks" / "clone_repos.yml",
        ["{{ _repo_group.slug }} — Pull latest changes (deploy key)"],
        {
            "_repo_group": {"slug": "slug", "branch": "main", "has_token": False,
                            "auth_svc": "web"},
            "_shared_repo_stat": {"stat": {"exists": True}},
            "git_deploy_build_dir": str(build),
            "git_deploy_known_hosts": "/dev/null",
        },
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _git(repo, "rev-parse", "HEAD") == head


def test_deploy_takes_the_same_lock_as_rebuild_sh():
    from test_rebuild_config import _local_service, _render_rebuild_sh

    script = _render_rebuild_sh(
        _local_service(), ["localapp"], git_deploy_services=["localapp"]
    )
    assert 'exec 200>"${REPO_DIR}/.git/rebuild.lock"' in script
    lock_tail = "~ '/repo/.git/rebuild.lock'"
    for auth in ("(token)", "(deploy key)"):
        task = _task("git_deploy", f"Pull latest changes {auth}", "clone_repos.yml")
        cmd = task["ansible.builtin.shell"]["cmd"]
        assert lock_tail in cmd and "'/shared/'" in cmd and "flock -x" in cmd
        assert "pull origin" not in cmd and "reset --hard FETCH_HEAD" in cmd
    build = _task("git_deploy", "Build Docker image", "build.yml")
    assert "{{ _repo_dir }}/.git/rebuild.lock" in build["ansible.builtin.command"]["cmd"]


# ── P3-38: :previous moves only after a good build ──────────────────────────


class _Images:
    """A fake docker whose images are files: <ref> holds the image id."""

    def __init__(self, tmp: Path) -> None:
        self.dir = tmp / "images"
        self.dir.mkdir()
        self.bin = tmp / "bin"
        _exe(self.bin / "docker", f'''
d={shlex.quote(str(self.dir))}
f() {{ echo "$d/${{1//\\//_}}"; }}
case "$1" in
  image)
    if [[ "$3" == --format ]]; then cat "$(f "$5")" 2>/dev/null || exit 1
    else [[ -f "$(f "$3")" ]] || exit 1; fi ;;
  tag) cp "$(f "$2")" "$(f "$3")" || exit 1 ;;
  buildx)
    [[ -z "${{BUILD_FAILS:-}}" ]] || exit 1
    while [[ $# -gt 0 ]]; do
      [[ "$1" == -t ]] && echo built > "$(f "$2")"
      shift
    done ;;
esac
''')

    def set(self, ref: str, image_id: str) -> None:
        (self.dir / ref.replace("/", "_")).write_text(image_id + "\n")

    def get(self, ref: str) -> str | None:
        path = self.dir / ref.replace("/", "_")
        return path.read_text().strip() if path.exists() else None


def _build_repo(tmp_path: Path) -> Path:
    sys.path.insert(0, str(ROOT / "filter_plugins"))
    from bay_filters import bay_repo_slug

    return tmp_path / "builds" / "shared" / bay_repo_slug("r", "main") / "repo"


def _run_build(tmp_path: Path, images: _Images, *, primary: bool = True, build_fails: bool = False):
    repo = _build_repo(tmp_path)
    if not repo.exists():
        repo.mkdir(parents=True)
        _git(repo, "init", "-q", "-b", "main")
        _commit(repo, "one")
    variables = {
        "_svc_name": "web",
        "services": {"web": {"build": {"repo": "r"}}},
        "git_deploy_image_prefix": "app",
        "git_deploy_build_dir": str(tmp_path / "builds"),
        "bay_buildx_builder": "bay-builder",
        "_build_dedup_map": {"web": {"primary": primary, "primary_svc": "main"}},
    }
    # The whole file, so the block and its `when` stay in place.
    play = [{"hosts": "localhost", "connection": "local", "gather_facts": False,
             "tasks": [{"ansible.builtin.include_tasks": str(GIT_DEPLOY / "tasks" / "build.yml")}]}]
    (tmp_path / "build-play.yml").write_text(yaml.safe_dump(play))
    (tmp_path / "vars.json").write_text(json.dumps(variables))
    env = {**os.environ, "PATH": f"{images.bin}:{os.environ['PATH']}",
           "ANSIBLE_NOCOLOR": "1", "ANSIBLE_FORCE_COLOR": "0",
           "ANSIBLE_LOCALHOST_WARNING": "0",
           "ANSIBLE_FILTER_PLUGINS": str(ROOT / "filter_plugins")}
    if build_fails:
        env["BUILD_FAILS"] = "1"
    proc = subprocess.run(
        [sys.executable, "-m", "ansible.cli.playbook", "-i", "localhost,",
         "-e", f"@{tmp_path / 'vars.json'}", str(tmp_path / "build-play.yml")],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=180,
    )
    return proc, _git(repo, "rev-parse", "--short=12", "HEAD")


def test_a_good_build_moves_previous_and_latest(tmp_path):
    images = _Images(tmp_path)
    images.set("app-web:latest", "old")
    images.set("app-web:previous", "older")
    proc, _ = _run_build(tmp_path, images)
    assert proc.returncode == 0, proc.stdout
    assert images.get("app-web:previous") == "old"
    assert images.get("app-web:latest") == "built"


def test_a_failed_build_keeps_the_rollback_target(tmp_path):
    images = _Images(tmp_path)
    images.set("app-web:latest", "old")
    images.set("app-web:previous", "older")
    proc, _ = _run_build(tmp_path, images, build_fails=True)
    assert proc.returncode != 0
    assert images.get("app-web:previous") == "older"
    assert images.get("app-web:latest") == "old"


def test_a_dedup_retag_moves_previous_too(tmp_path):
    images = _Images(tmp_path)
    images.set("app-web:latest", "old")
    repo = _build_repo(tmp_path)
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo, "one")
    sha = _git(repo, "rev-parse", "--short=12", "HEAD")
    images.set(f"app-main:{sha}", "shared")
    proc, _ = _run_build(tmp_path, images, primary=False)
    assert proc.returncode == 0, proc.stdout
    assert images.get("app-web:previous") == "old"
    assert images.get("app-web:latest") == "shared"


def test_the_same_image_leaves_previous_alone(tmp_path):
    images = _Images(tmp_path)
    images.set("app-web:latest", "built")
    images.set("app-web:previous", "older")
    proc, _ = _run_build(tmp_path, images)
    assert proc.returncode == 0, proc.stdout
    assert images.get("app-web:previous") == "older"


# ── P3-39: build args by name ───────────────────────────────────────────────


def test_remote_build_passes_build_args_by_name():
    task = _task("git_deploy", "Build and push Docker image on build server", "remote_build.yml")
    args = {"TITLE": "My App", "QUOTE": "it's \"x\""}
    argv = shlex.split(jinja2.Environment().from_string(
        task["ansible.builtin.command"]["cmd"]
    ).render(
        _selected_builder={"stdout": "b"}, _image_repo="r/app", _image_ref="r/app:latest",
        _remote_sha={"stdout": "a" * 12}, _dockerfile="Dockerfile", _context=".",
        _build={"args": args}, _svc_name="app", git_deploy_remote_build_dir="/x",
        bay_buildx_builder="b",
    ))
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "--build-arg"] == ["TITLE", "QUOTE"]
    assert not any("My App" in a for a in argv)
    assert task["environment"] == "{{ _build.args | default({}) }}"


# ── P3-09b / P3-45: handlers run now; bayd is checked ───────────────────────


def test_headscale_flushes_its_handlers_last():
    last = _tasks("headscale")[-1]
    assert last["ansible.builtin.meta"] == "flush_handlers"
    handler = yaml.safe_load((ROLES / "headscale" / "handlers" / "main.yml").read_text())[0]
    assert any("_headscale_container_exists" in w for w in handler["when"])


def test_bayd_marker_is_written_after_the_restart_and_the_health_check():
    names = [t.get("name") or "" for t in _walk(_tasks("bayd"))]
    version = names.index("Require Python 3.11 or newer for bayd")
    first_write = names.index("Ensure bayd installation directory exists")
    flush = names.index("Run the pending bayd restart")
    health = names.index("Wait for bayd to answer /v1/health")
    marker = names.index("Record shipped bayd package version marker")
    assert version < first_write < flush < health < marker
    health_task = _task("bayd", "Wait for bayd to answer /v1/health")
    assert health_task["retries"] > 1 and health_task["when"] == "not ansible_check_mode"
    assert _task("bayd", "Unpack bayd package bundle on host")["changed_when"] is True


@pytest.mark.parametrize("reported,ok", [("3.10", False), ("3.11", True), ("", False)])
def test_bayd_python_version_check(tmp_path, reported, ok):
    python = tmp_path / "python3"
    _exe(python, f"echo {reported}\n")
    proc = run_role_tasks(
        tmp_path, ROLES / "bayd" / "tasks" / "main.yml",
        ["Read the Python version of bayd_python_bin", "Require Python 3.11 or newer for bayd"],
        {"bayd_python_bin": str(python)},
    )
    assert (proc.returncode == 0) is ok, proc.stdout


def test_bayd_stop_waits_for_the_shutdown_grace():
    from bayd.config import BaydConfig

    unit = (ROLES / "bayd" / "templates" / "bayd.service.j2").read_text()
    stop = int(re.search(r"^TimeoutStopSec=(\d+)$", unit, re.M).group(1))
    assert stop > BaydConfig.__dataclass_fields__["shutdown_grace_seconds"].default


# ── P3-44: a failed identity build runs again ───────────────────────────────


@pytest.mark.parametrize("state", ["missing", "stale", "current"])
def test_identity_image_builds_when_its_hash_is_not_there(tmp_path, state):
    files = sorted((ROLES / "tailnet_identity" / "files" / "tailnet-identity").glob("*"))
    assert files
    log = tmp_path / "docker.log"
    label = tmp_path / "label"
    _exe(tmp_path / "bin" / "docker", f'''
echo "$1" >> {shlex.quote(str(log))}
if [[ "$1" == image ]]; then cat {shlex.quote(str(label))} 2>/dev/null || exit 1; fi
if [[ "$1" == build ]]; then
  for a in "$@"; do
    case "$a" in bay.build-context=*) echo "${{a#*=}}" > {shlex.quote(str(label))} ;; esac
  done
fi
''')
    if state == "stale":
        label.write_text("0" * 64 + "\n")
    names = [
        "Hash the tailnet-identity build context",
        "Read the build context hash of the tailnet-identity image",
        "Build tailnet-identity image",
    ]
    variables = {
        "role_path_for_test": str(ROLES / "tailnet_identity"),
        "tailnet_identity_image": "id:local",
        "stack_dir": str(tmp_path),
    }

    def role_path(task):
        return json.loads(json.dumps(task).replace("role_path ~", "role_path_for_test ~"))

    def run():
        proc = run_role_tasks(
            tmp_path, ROLES / "tailnet_identity" / "tasks" / "main.yml", names,
            variables, path_dir=tmp_path / "bin", transform=role_path,
        )
        assert proc.returncode == 0, proc.stdout
        builds = log.read_text().split().count("build")
        log.write_text("")
        return builds

    if state == "current":
        assert run() == 1
    assert run() == (0 if state == "current" else 1)
    assert run() == 0


# ── P3-46 / P3-48: alert results and timeouts ───────────────────────────────


def _snippet(tmp_path: Path) -> str:
    env = make_ansible_env(ROLES / "alert_channel" / "templates")
    return env.get_template("_notify.sh.j2").render(
        alert_env_path=str(tmp_path / "none"),
        alert_policy_path=str(tmp_path / "mutes"),
    )


@pytest.mark.parametrize("codes,token,result", [
    ("200", True, "sent"), ("500", True, "failed"), ("", False, "nosink"),
])
def test_bay_notify_reports_what_happened(tmp_path, codes, token, result):
    _exe(tmp_path / "bin" / "curl", f"printf '%s' {codes or '200'}\n")
    script = "set -euo pipefail\n"
    if token:
        script += "TELEGRAM_BOT_TOKEN=t\nTELEGRAM_CHAT_ID=c\n"
    script += _snippet(tmp_path)
    script += '\nbay_notify alerts.test hi\necho "rc=$? ${BAY_NOTIFY_RESULT}"\n'
    proc = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True,
        env={**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"},
    )
    assert proc.stdout.strip() == f"rc=0 {result}", proc.stderr


def test_bay_notify_reports_a_mute(tmp_path):
    (tmp_path / "mutes").write_text(
        "BAY_ALERTS_SCHEMA=1\nBAY_ALERTS_MUTE_UNTIL=99999999999\nBAY_ALERTS_MUTE=alerts.test\n"
    )
    script = "set -euo pipefail\n" + _snippet(tmp_path)
    script += '\nbay_notify alerts.test hi\necho "rc=$? ${BAY_NOTIFY_RESULT}"\n'
    proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert proc.stdout.strip() == "rc=0 muted", proc.stderr


def test_disk_alert_retries_after_a_failed_send(tmp_path):
    env = make_ansible_env(ROLES / "outbound_monitor" / "templates")
    script = tmp_path / "disk.sh"
    script.write_text(env.get_template("bay-disk-alert.sh.j2").render(
        alert_env_path=str(tmp_path / "none"),
        alert_policy_path=str(tmp_path / "mutes"),
        outbound_check_state_dir=str(tmp_path / "state"),
        disk_alert_warn_pct=80, disk_alert_page_pct=90,
        inventory_hostname="box",
    ))
    bin_dir = tmp_path / "bin"
    _exe(bin_dir / "df", 'if [[ "$1" == --output=pcent ]]; then echo Use%; echo 95%; fi\n')
    _exe(bin_dir / "docker", "exit 0\n")
    _exe(bin_dir / "curl", f'printf "%s" "$(cat {shlex.quote(str(tmp_path / "code"))})"\n')
    run_env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
               "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "c"}
    state = tmp_path / "state" / "disk-alert.state"
    (tmp_path / "code").write_text("500")
    proc = subprocess.run(["bash", str(script)], capture_output=True, text=True, env=run_env)
    assert proc.returncode == 0 and not state.exists(), proc.stderr
    (tmp_path / "code").write_text("200")
    proc = subprocess.run(["bash", str(script)], capture_output=True, text=True, env=run_env)
    assert "sent telegram" in proc.stderr and state.read_text().strip() == "page"


def test_reboot_alert_saves_last_alert_only_after_a_send():
    text = (ROLES / "outbound_monitor" / "templates" / "bay-reboot-alert.sh.j2").read_text()
    tail = text.split('bay_notify host.reboot_pending "${message}"', 1)[1]
    gate = r'case "\$\{BAY_NOTIFY_RESULT:-nosink\}" in\s+sent \| nosink\)\s+last_alert='
    assert re.search(gate, tail)


def test_every_alert_curl_has_a_time_limit():
    text = (ROLES / "alert_channel" / "templates" / "_notify.sh.j2").read_text()
    code = re.sub(r"\{#.*?#\}", "", text, flags=re.S).replace("\\\n", " ")
    calls = [line for line in code.splitlines() if re.search(r"(\$\(|\| )\s*curl -", line)]
    assert len(calls) >= 5
    assert all("--max-time" in line for line in calls), calls


# ── P3-47: a new token restarts the monitor ─────────────────────────────────


def test_monitor_unit_follows_the_alert_env_checksum():
    env = make_ansible_env(ROLES / "docker_monitor" / "templates")
    unit = env.get_template("docker-monitor.service.j2")

    def render(**extra):
        return unit.render(ansible_managed="t", docker_monitor_script_path="/x", **extra)

    old = render(_docker_monitor_alert_env={"stat": {"exists": True, "checksum": "a"}})
    new = render(_docker_monitor_alert_env={"stat": {"exists": True, "checksum": "b"}})
    assert old != new
    assert "sha256: none" in render(_docker_monitor_alert_env={"stat": {"exists": False}})
    assert "sha256: none" in render()


# ── P3-49a: a disabled timer does not fail the run ──────────────────────────


def test_no_task_masks_a_timer_that_bay_writes():
    for task in _walk(_tasks("outbound_monitor")):
        systemd = task.get("ansible.builtin.systemd") or {}
        if systemd.get("state") == "stopped":
            assert not systemd.get("masked"), task["name"]


# ── P2-20: a box without `group` keeps its DNS records ──────────────────────


@pytest.mark.parametrize("template", ["extra-records.json.j2", "config.yaml.j2"])
@pytest.mark.parametrize("host,expected", [
    ({"group_names": ["production"]}, True),
    ({"region": "eu", "group_names": ["staging"]}, False),
    ({"region": "production", "group_names": []}, True),
])
def test_split_dns_matches_group_names_too(template, host, expected):
    env = make_ansible_env(ROLES / "headscale" / "templates")
    services = {"admin": {
        "regions": ["production"], "access": "vpn", "domains": ["admin.example.com"],
    }}
    out = env.get_template(template).render(
        ansible_managed="t", headscale_domain="hs.example.com",
        headscale_tailnet_cidr=["100.64.0.0/10"],
        headscale_magic_dns_domain="t.internal", headscale_server_tailnet_ip="100.64.0.1",
        groups={"all": ["box"]}, inventory_hostname="box",
        hostvars={"box": {**host, "services": services}},
        tailnet_proxies={}, headscale_extra_dns_records=[],
    )
    assert ("admin.example.com" in out) is expected
