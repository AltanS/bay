"""P0 Ansible role security, reliability, filter-dedup, and M114 swap parity tests."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import make_ansible_env  # noqa: E402
from test_rebuild_config import _render_rebuild_sh  # noqa: E402


def _walk_tasks(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for task in tasks:
        out.append(task)
        for key in ("block", "rescue", "always"):
            out.extend(_walk_tasks(task.get(key) or []))
    return out


def _find_task(rel_path: str, name: str) -> dict[str, Any]:
    tasks = _walk_tasks(yaml.safe_load((ROOT / rel_path).read_text()))
    matches = [t for t in tasks if t.get("name") == name]
    assert len(matches) == 1, f"expected 1 task {name!r} in {rel_path}, found {len(matches)}"
    return matches[0]


# ── 1. no_log: true & plaintext secret leaks ─────────────────────────────────


class TestNoLogHardening:
    """Every task that renders secret-bearing templates or env carries no_log: true."""

    @pytest.mark.parametrize(
        ("rel_path", "task_name"),
        [
            ("roles/deploy_stack/tasks/main.yml", "Generate service env files"),
            ("roles/deploy_stack/tasks/main.yml", "Generate accessory env files"),
            ("roles/deploy_stack/tasks/main.yml", "Generate webhook receiver env file"),
            ("roles/deploy_stack/tasks/main.yml", "Generate watchtower env file"),
            (
                "roles/deploy_stack/tasks/env_scratch.yml",
                "Render the service env files into the scratch directory",
            ),
            (
                "roles/deploy_stack/tasks/env_scratch.yml",
                "Render the accessory env files into the scratch directory",
            ),
            (
                "roles/deploy_stack/tasks/env_scratch.yml",
                "Render the webhook receiver env file into the scratch directory",
            ),
            (
                "roles/deploy_stack/tasks/env_scratch.yml",
                "Render the watchtower env file into the scratch directory",
            ),
            ("roles/backup/tasks/main.yml", "Generate backup scripts for accessories"),
            ("roles/backup/tasks/main.yml", "Write restic environment file for CLI"),
            ("roles/backup/tasks/main.yml", "Generate maintenance scripts for accessories"),
            ("roles/backup/tasks/init-repos.yml", "Check if restic repository exists for {{ item.name }}"),
            ("roles/backup/tasks/init-repos.yml", "Initialize restic repository for {{ item.name }}"),
            ("roles/git_deploy/tasks/render_rebuild_script.yml", "Deploy rebuild script"),
            ("roles/git_deploy/tasks/systemd.yml", "Deploy rebuild script"),
        ],
    )
    def test_secret_task_sets_no_log_true(self, rel_path: str, task_name: str) -> None:
        task = _find_task(rel_path, task_name)
        assert task.get("no_log") is True, f"{rel_path}::{task_name} is missing no_log: true"

    def test_restic_env_mode_is_0600(self) -> None:
        task = _find_task("roles/backup/tasks/main.yml", "Write restic environment file for CLI")
        assert task["ansible.builtin.template"]["mode"] == "0600"


class TestBackupCredentialIsolation:
    """Restic/S3 secrets live only in quoted restic.env, never in backup/maintenance scripts."""

    _RESTIC_PW = "pw$(id)`uname`'\"$HOME"
    _S3_KEY = "AKIA$(whoami)KEY"
    _S3_SECRET = "sec'\"`id`$(echo pwn)\\end"

    def _render_backup_tmpl(self, name: str, **extra: Any) -> str:
        env = make_ansible_env(ROOT / "roles" / "backup" / "templates")
        ctx: dict[str, Any] = {
            "ansible_managed": "managed",
            "accessory_name": "postgres",
            "method": "pg_dump",
            "retain": 7,
            "repo": "s3:s3.example.com/bucket/backups/box/postgres",
            "accessory_config": {"env": {"clear": {"POSTGRES_USER": "app", "POSTGRES_DB": "app"}}},
            "bound_databases": [],
            "backup_restic_password": self._RESTIC_PW,
            "backup_s3_access_key_id": self._S3_KEY,
            "backup_s3_secret_access_key": self._S3_SECRET,
            "backup_s3_endpoint": "s3.example.com",
            "backup_s3_bucket": "bucket",
            "backup_s3_prefix": "backups",
            "backup_scripts_dir": "/opt/bay/backup",
            "backup_lock_dir": "/opt/bay/backup/locks",
            "backup_restic_bin": "/usr/local/bin/restic",
            "docker_monitor_alert_header": "",
            "docker_monitor_alert_footer": "",
            "inventory_hostname": "box-1",
            "region": "",
            "headscale_server_tailnet_ip": "",
            **extra,
        }
        return env.get_template(name).render(**ctx)

    def test_restic_env_quotes_hostile_values_and_preserves_bytes_on_source(
        self, tmp_path: Path
    ) -> None:
        rendered = self._render_backup_tmpl("restic.env.j2")
        assert "export RESTIC_PASSWORD=" in rendered
        assert "export AWS_ACCESS_KEY_ID=" in rendered
        assert "export AWS_SECRET_ACCESS_KEY=" in rendered
        env_file = tmp_path / "restic.env"
        env_file.write_text(rendered)
        # Source in bash and verify exact byte-for-byte roundtrip with zero command expansion.
        proc = subprocess.run(
            [
                "bash",
                "-c",
                f'set -euo pipefail; . "{env_file}"; '
                'python3 -c \'import json, os; print(json.dumps({'
                '"pw": os.environ["RESTIC_PASSWORD"], '
                '"ak": os.environ["AWS_ACCESS_KEY_ID"], '
                '"sk": os.environ["AWS_SECRET_ACCESS_KEY"]}))\'',
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        got = json.loads(proc.stdout)
        assert got == {"pw": self._RESTIC_PW, "ak": self._S3_KEY, "sk": self._S3_SECRET}

    @pytest.mark.parametrize("tmpl", ["backup.sh.j2", "maintenance.sh.j2"])
    def test_scripts_do_not_embed_restic_or_s3_secrets(self, tmpl: str) -> None:
        rendered = self._render_backup_tmpl(tmpl)
        for secret in (self._RESTIC_PW, self._S3_KEY, self._S3_SECRET):
            assert secret not in rendered, f"{tmpl} leaked secret into rendered script"
        assert "RESTIC_ENV_FILE=/opt/bay/backup/restic.env" in rendered
        assert '. "$RESTIC_ENV_FILE"' in rendered

    def test_backup_sh_fails_fast_when_restic_env_missing_and_unset(self, tmp_path: Path) -> None:
        rendered = self._render_backup_tmpl(
            "backup.sh.j2",
            backup_scripts_dir=str(tmp_path / "missing-dir"),
            backup_lock_dir=str(tmp_path / "locks"),
        )
        script = tmp_path / "backup.sh"
        script.write_text(rendered)
        env = {k: v for k, v in os.environ.items() if k != "RESTIC_PASSWORD"}
        proc = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)
        assert proc.returncode == 1
        assert "restic credentials file not readable" in proc.stderr

    def test_mysqldump_uses_safe_flags(self) -> None:
        rendered = self._render_backup_tmpl(
            "backup.sh.j2",
            accessory_name="mysql",
            method="mysql",
            accessory_config={
                "env": {"clear": {"MYSQL_ROOT_PASSWORD": "pw", "MYSQL_DATABASE": "app"}}
            },
        )
        assert (
            'mysqldump --single-transaction --quick --routines --triggers -u "${MYSQL_USER_VALUE}" "${MYSQL_DB_VALUE}"'
            in rendered
        )


class TestBuildSecretsQuoting:
    """BUILD_SECRETS in rebuild.sh.j2 must never expand $, `, ", \\, or newlines."""

    def test_hostile_build_secret_survives_bash_verbatim(self, tmp_path: Path) -> None:
        hostile = "line1 $(id) `uname` \"$HOME\" 'sq' \\slash\nline2 $PATH"
        services = {
            "web": {
                "build": {
                    "repo": "https://github.com/acme/web.git",
                    "branch": "main",
                    "strategy": "remote",
                    "secrets": {"npmrc": hostile},
                },
                "image": "zot.example.com/acme/web:latest",
                "access": "public",
                "domains": ["web.example.com"],
                "ports": {"internal": 3000},
            }
        }
        rendered = _render_rebuild_sh(services, ["web"])
        # Script itself must pass bash syntax check.
        chk = subprocess.run(["bash", "-n"], input=rendered, capture_output=True, text=True)
        assert chk.returncode == 0, chk.stderr

        # Extract the BUILD_SECRETS declaration and evaluate in bash to confirm zero expansion.
        start = rendered.index("declare -A BUILD_SECRETS=(")
        end = rendered.index("  )", start) + 3
        decl = rendered[start:end]
        out_file = tmp_path / "secret.out"
        proc = subprocess.run(
            [
                "bash",
                "-c",
                f"set -euo pipefail\n{decl}\nprintf '%s' \"${{BUILD_SECRETS[npmrc]}}\" > \"{out_file}\"",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        assert proc.returncode == 0
        assert out_file.read_text() == hostile


# ── 2. nftables handler ──────────────────────────────────────────────────────


def test_nftables_handler_uses_atomic_nft_reload_only() -> None:
    handlers = yaml.safe_load((ROOT / "roles/nftables/handlers/main.yml").read_text())
    assert len(handlers) == 1
    h = handlers[0]
    assert h["name"] == "Reload nftables"
    assert "nft -f " in h["ansible.builtin.command"]["cmd"]
    assert "notify" not in h


# ── 3. SSH authorized_key exclusivity ────────────────────────────────────────


def test_users_role_revokes_removed_ssh_keys_exclusively_per_user() -> None:
    task = _find_task("roles/users/tasks/main.yml", "Deploy SSH authorized keys")
    ak = task["ansible.posix.authorized_key"]
    assert ak["user"] == "{{ item.name }}"
    assert ak["exclusive"] is True
    assert "item.get('keys'" in ak["key"]
    assert "join('\\n')" in ak["key"] or 'join("\\n")' in ak["key"]
    # Verify the YAML-decoded Jinja2 expression renders newline-joined keys and
    # does NOT hit Python's dict.keys method trap for users with or without `keys`.
    env = make_ansible_env(ROOT / "roles/users/tasks")
    rendered = env.from_string(ak["key"]).render(
        item={"name": "alice", "keys": ["ssh-ed25519 AAAA alice@a", "ssh-ed25519 BBBB alice@b"]}
    )
    assert rendered == "ssh-ed25519 AAAA alice@a\nssh-ed25519 BBBB alice@b"
    assert env.from_string(ak["key"]).render(item={"name": "service"}) == ""
    assert task["loop"] == "{{ users }}"
    when_expr = "{{ " + str(task["when"]) + " }}"
    assert env.from_string(when_expr).render(item={"name": "alice", "keys": ["k1"]}) == "True"
    assert env.from_string(when_expr).render(item={"name": "alice", "keys": []}) == "False"
    assert env.from_string(when_expr).render(item={"name": "service"}) == "False"


# ── 5. Filter plugin deduplication ───────────────────────────────────────────


def test_container_lifecycle_filter_plugin_is_a_deduplicated_shim() -> None:
    top_path = ROOT / "filter_plugins" / "bay_filters.py"
    role_path = ROOT / "roles" / "container_lifecycle" / "filter_plugins" / "bay_filters.py"

    def _load(path: Path, name: str):
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    top = _load(top_path, "_dedup_top")
    role = _load(role_path, "_dedup_role")

    assert "bay_log_rotation_spec" in top.FilterModule().filters()
    assert "bay_log_rotation_spec" in role.FilterModule().filters()
    # Every re-exported function originates from top-level filter_plugins/bay_filters.py.
    for fn_name in (
        "bay_log_rotation_spec",
        "bay_traefik_labels",
        "bay_split_dns_domains",
        "bay_basic_auth_hash",
    ):
        assert Path(getattr(role, fn_name).__code__.co_filename).resolve() == top_path.resolve()
    # Role file stays tiny (a shim, not a 900-line copy).
    assert len(role_path.read_text().splitlines()) < 60


# ── 6. M114: spec persistence in reconcile.yml & swap delegation in rebuild.sh ──


def test_reconcile_persists_non_secret_service_specs(tmp_path: Path) -> None:
    """Running the real reconcile.yml spec-persistence tasks writes mode 0640 JSON
    without decrypted env secrets while preserving env_file and full container spec."""
    reconcile_tasks = _walk_tasks(
        yaml.safe_load((ROOT / "roles/container_lifecycle/tasks/reconcile.yml").read_text())
    )
    wanted = [
        "Reset the reconcile bundle entries",
        "Read the rendered env files in one pass",
        "Fail with the list of env files that could not be read",
        "Build reconcile bundle entries",
        "Build persisted non-secret service specs",
        "Ensure persisted service specs directory exists",
        "Persist non-secret service specs for webhook swaps",
    ]
    by_name = {t["name"]: t for t in reconcile_tasks if "name" in t}
    lifted = []
    for name in wanted:
        t = yaml.safe_load(yaml.safe_dump(by_name[name]))
        for mod in ("ansible.builtin.file", "ansible.builtin.copy"):
            if mod in t:
                t[mod].pop("owner", None)
                t[mod].pop("group", None)
        lifted.append(t)

    stack = tmp_path / "stack"
    (stack / "env").mkdir(parents=True)
    env_file = stack / "env" / "web.env"
    env_file.write_text("DATABASE_URL=postgres://secret_pass@db/app\nPUBLIC_FLAG=1\n")

    specs = [
        {
            "name": "web",
            "image": "zot.example.com/acme/web:latest",
            "type": "service",
            "env_file": str(env_file),
            "volumes": ["bay_uploads:/data"],
            "networks": ["services"],
            "ports": [],
            "command": ["gunicorn", "app:wsgi"],
            "entrypoint": ["/usr/bin/tini", "--"],
            "user": "1000:1000",
            "cap_drop": ["ALL"],
            "read_only": True,
            "tmpfs": ["/tmp:size=64m"],
            "healthcheck": {"test": ["CMD", "curl", "-f", "http://localhost:8000/up"]},
            "log_driver": "json-file",
            "log_options": {"max-size": "50m", "max-file": "3"},
            "zero_downtime": True,
            "build": True,
            "release": "python manage.py migrate",
            "labels": {"traefik.enable": "true"},
        },
        {
            "name": "postgres",
            "image": "postgres:17",
            "type": "accessory",
            "networks": ["services"],
            "labels": {},
        },
    ]

    play = [{"hosts": "localhost", "connection": "local", "gather_facts": False, "tasks": lifted}]
    (tmp_path / "play.yml").write_text(yaml.safe_dump(play))
    (tmp_path / "vars.json").write_text(
        json.dumps({"stack_dir": str(stack), "stack_name": "acme", "_reconcile_specs": specs})
    )
    (tmp_path / "ansible.cfg").write_text("[defaults]\n")
    env = {
        **os.environ,
        "ANSIBLE_CONFIG": str(tmp_path / "ansible.cfg"),
        "ANSIBLE_LOCAL_TEMP": str(tmp_path / "ansible-tmp"),
        "ANSIBLE_REMOTE_TEMP": str(tmp_path / "ansible-remote-tmp"),
        "ANSIBLE_FILTER_PLUGINS": str(ROOT / "filter_plugins"),
        "ANSIBLE_NOCOLOR": "1",
        "ANSIBLE_LOCALHOST_WARNING": "0",
        "ANSIBLE_INVENTORY_UNPARSED_WARNING": "0",
        "ANSIBLE_PYTHON_INTERPRETER": sys.executable,
    }
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "ansible.cli.playbook",
            "-i",
            "localhost,",
            "-e",
            f"@{tmp_path / 'vars.json'}",
            str(tmp_path / "play.yml"),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

    spec_path = stack / ".reconcile-specs" / "web.json"
    assert spec_path.exists()
    assert (spec_path.stat().st_mode & 0o777) == 0o640
    # Accessories are NOT written to .reconcile-specs/ (only services).
    assert not (stack / ".reconcile-specs" / "postgres.json").exists()

    raw = spec_path.read_text()
    assert "secret_pass" not in raw, "decrypted secret leaked into .reconcile-specs/web.json!"
    data = json.loads(raw)
    assert data["name"] == "web"
    assert data["type"] == "service"
    assert data["env"] == {}
    assert data["env_file"] == str(env_file)
    assert data["config_hash"]
    assert data["entrypoint"] == ["/usr/bin/tini", "--"]
    assert data["command"] == ["gunicorn", "app:wsgi"]
    assert data["user"] == "1000:1000"
    assert data["cap_drop"] == ["ALL"]
    assert data["read_only"] is True
    assert data["tmpfs"] == ["/tmp:size=64m"]
    assert data["log_driver"] == "json-file"
    assert data["log_options"] == {"max-size": "50m", "max-file": "3"}
    assert data["zero_downtime"] is True
    assert data["release"] == "python manage.py migrate"
    assert data["stack"] == "acme"
    assert data["managed_label"] == "bay.managed"
    assert "env_file_change" not in data

    # Must parse cleanly through bay_reconcile.bundle.spec_from_dict() and swap._load_spec().
    from bay_reconcile.bundle import spec_from_dict
    from bay_reconcile.swap import _load_spec

    parsed = spec_from_dict(data)
    assert parsed.name == "web"
    assert parsed.entrypoint == ["/usr/bin/tini", "--"]
    assert parsed.cap_drop == ("ALL",)
    assert parsed.read_only is True
    assert parsed.zero_downtime is True

    class _DummyClient:
        def inspect(self, name: str):
            raise AssertionError("config_hash already present, inspect not needed")

    loaded = _load_spec(data, image="zot.example.com/acme/web:abc123", client=_DummyClient())
    assert loaded.image == "zot.example.com/acme/web:abc123"
    assert loaded.env == {"DATABASE_URL": "postgres://secret_pass@db/app", "PUBLIC_FLAG": "1"}
    assert loaded.config_hash == data["config_hash"]


class TestRebuildSwapDelegation:
    """rebuild.sh delegates to bay_reconcile.swap when .reconcile-specs and .reconcile exist."""

    _IMAGE_REF = "zot.example.com/acme/app:latest"
    _OLD_ID = "sha256:" + "1" * 64
    _NEW_ID = "sha256:" + "2" * 64

    _FAKE_DOCKER = r"""#!/usr/bin/env bash
echo "docker $*" >>"${FAKE}/calls.log"
fmt=""
for ((i = 1; i <= $#; i++)); do
  [[ "${!i}" == "--format" || "${!i}" == "-f" ]] && { j=$((i + 1)); fmt="${!j}"; }
done
case "$1" in
  pull) exit 0 ;;
  inspect)
    [[ -f "${FAKE}/container" ]] || exit 1
    case "${fmt}" in
      "{{.Image}}") cat "${FAKE}/container" ;;
      "{{.Id}}") echo "abcdef1234567890" ;;
      "{{.State.Running}} {{.State.Restarting}}") echo "true false" ;;
      "{{.State.Running}} {{.State.Restarting}} {{.RestartCount}}") echo "true false 0" ;;
      "{{.State.Running}}") echo "true" ;;
      *"State.Health"*) echo healthy ;;
      *) echo "" ;;
    esac
    exit 0 ;;
  image)
    case "${fmt}" in
      "{{.Id}}") cat "${FAKE}/pulled" ;;
      *) echo "[]" ;;
    esac
    exit 0 ;;
  *) exit 0 ;;
esac
"""

    _FAKE_PYTHON = r"""#!/usr/bin/env bash
echo "PYTHONPATH=${PYTHONPATH:-} python3 $*" >>"${FAKE}/python.log"
if [[ "$*" == *"bay_reconcile.swap"* ]]; then
  if [[ -f "${FAKE}/swap_fails" ]]; then
    echo "canary unhealthy: kept old container" >&2
    exit 1
  fi
  cp "${FAKE}/pulled" "${FAKE}/container"
  echo "canary-swapped app"
  exit 0
fi
exit 0
"""

    def _run_pull(
        self,
        tmp_path: Path,
        *,
        with_spec: bool = True,
        with_log_retention: bool = False,
        swap_fails: bool = False,
    ) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
        svc: dict[str, Any] = {
            "build": {
                "repo": "https://github.com/acme/app.git",
                "branch": "main",
                "strategy": "remote",
            },
            "image": self._IMAGE_REF,
            "access": "public",
            "domains": ["app.example.com"],
            "ports": {"internal": 8000},
        }
        if with_log_retention:
            svc["log_retention"] = {"days": 7, "mode": "normal"}

        rendered = _render_rebuild_sh({"app": svc}, ["app"])
        stack = tmp_path / "stack"
        fake = tmp_path / "fake"
        bin_dir = tmp_path / "bin"
        for d in (stack / "triggers", stack / "state", fake, bin_dir, tmp_path / "failed"):
            d.mkdir(parents=True, exist_ok=True)
        if with_spec:
            (stack / ".reconcile").mkdir(parents=True)
            (stack / ".reconcile-specs").mkdir(parents=True)
            (stack / ".reconcile-specs" / "app.json").write_text(json.dumps({"name": "app"}))
        if swap_fails:
            (fake / "swap_fails").write_text("1")

        text = (
            rendered.replace("/opt/teststack", str(stack))
            .replace("/var/lib/bay/failed-commits", str(tmp_path / "failed"))
            .replace("/etc/bay/alert.env", str(tmp_path / "no-alert.env"))
        )
        script = tmp_path / "rebuild.sh"
        script.write_text(text)

        for name, body in (
            ("docker", self._FAKE_DOCKER),
            ("python3", self._FAKE_PYTHON),
            ("curl", "#!/usr/bin/env bash\necho 200\n"),
            ("sleep", "#!/usr/bin/env bash\nexit 0\n"),
        ):
            p = bin_dir / name
            p.write_text(body)
            p.chmod(0o755)

        (fake / "container").write_text(self._OLD_ID)
        (fake / "pulled").write_text(self._NEW_ID)
        (stack / "triggers" / "app.trigger").write_text("corr-swap\npull\nabc123def456\n")
        env = {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "FAKE": str(fake),
            "HOME": str(tmp_path),
        }
        proc = subprocess.run(
            ["bash", str(script), "app"], env=env, capture_output=True, text=True, timeout=60
        )
        return proc, stack, fake

    def test_pull_path_delegates_to_bay_reconcile_swap(self, tmp_path: Path) -> None:
        proc, stack, fake = self._run_pull(tmp_path, with_spec=True, with_log_retention=False)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        py_calls = (fake / "python.log").read_text()
        docker_calls = (fake / "calls.log").read_text()

        assert f"PYTHONPATH={stack}/.reconcile python3 -m bay_reconcile.swap " in py_calls
        assert f"{stack}/.reconcile-specs/app.json --image {self._IMAGE_REF}" in py_calls
        assert "--canary-timeout 90" in py_calls
        assert "--stop-timeout 30" in py_calls
        assert "--release-timeout 600" in py_calls
        assert "--log-flush-unit" not in py_calls
        # Did NOT fall back to legacy stop/rm/run.
        assert "docker stop app" not in docker_calls
        assert "docker rm app" not in docker_calls
        assert "docker run " not in docker_calls

    def test_pull_path_passes_log_flush_flags_when_log_retention_enabled(
        self, tmp_path: Path
    ) -> None:
        proc, _stack, fake = self._run_pull(tmp_path, with_spec=True, with_log_retention=True)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        py_calls = (fake / "python.log").read_text()
        assert "--log-flush-unit bay-logarchive" in py_calls
        assert "--log-flush-timeout 30" in py_calls
        assert "--log-flush-systemctl /usr/bin/systemctl" in py_calls

    def test_pull_path_swap_failure_restores_tag_and_keeps_live_container(
        self, tmp_path: Path
    ) -> None:
        proc, stack, fake = self._run_pull(tmp_path, with_spec=True, swap_fails=True)
        assert proc.returncode == 1
        docker_calls = (fake / "calls.log").read_text()
        assert f"docker tag {self._OLD_ID} {self._IMAGE_REF}" in docker_calls
        assert "docker stop app" not in docker_calls
        assert "docker rm app" not in docker_calls
        state = json.loads((stack / "state" / "app.json").read_text())
        assert state["consecutive_failures"] == 1
        assert state["last_failure"]["stage"] == "Container swap"

    def test_local_build_path_delegates_to_bay_reconcile_swap(self, tmp_path: Path) -> None:
        services = {
            "localapp": {
                "build": {
                    "repo": "git@github.com:acme/localapp.git",
                    "branch": "main",
                },
                "access": "public",
                "domains": ["localapp.example.com"],
                "ports": {"internal": 8080},
            }
        }
        rendered = _render_rebuild_sh(services, ["localapp"], git_deploy_services=["localapp"])
        local_section = rendered[rendered.index("# ── Local strategy:"):]
        assert "if _can_reconcile_swap; then" in local_section
        assert '_reconcile_swap "${IMAGE_NAME}:latest"' in local_section
        # Verify local build secrets no longer use /tmp/build-secret-
        assert "/tmp/build-secret-" not in local_section
        assert 'LOCAL_SECRETS_DIR="${BUILD_DIR}/.secrets"' in local_section
        # Verify bash syntax is valid.
        chk = subprocess.run(["bash", "-n"], input=rendered, capture_output=True, text=True)
        assert chk.returncode == 0, chk.stderr
