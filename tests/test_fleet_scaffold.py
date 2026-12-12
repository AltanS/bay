"""Tests for `bay fleet init --scaffold` and the v2 `example/` fleet template."""

from __future__ import annotations

import json
import stat
import subprocess
import tomllib
from pathlib import Path

import pytest
from typer.testing import CliRunner

from bay_cli import bay_toml, cli, fleet
from bay_cli.commands import fleet_cmd
from bay_cli.fleet import FLEET_FILE, load_fleet_file

runner = CliRunner()

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _git(path: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-c", "user.email=t@example.test", "-c", "user.name=t", "-C", str(path), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return out.stdout.strip()


@pytest.fixture
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("BAY_FLEET", raising=False)
    monkeypatch.delenv("BAY_FLEET_NAME", raising=False)
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@example.test")
    return home


def test_fleet_init_scaffold_creates_ready_skeleton(isolated_home: Path) -> None:
    result = runner.invoke(
        cli.app,
        [
            "fleet",
            "init",
            "starter",
            "--scaffold",
            "--domain",
            "example.org",
            "--email",
            "ops@example.org",
        ],
    )
    assert result.exit_code == 0, result.output

    dest = isolated_home / ".config" / "bay" / "fleets" / "starter"
    doc = load_fleet_file(dest)
    assert doc["name"] == "starter"
    assert doc["format"] == 2
    assert doc["default_domain"] == "example.org"
    assert doc["primary_env"] == "production"

    # Expected skeleton files
    expected_tracked = {
        FLEET_FILE,
        ".gitignore",
        "hosts/production",
        "group_vars/all/main.yml",
        "group_vars/all/access_gateway.yml",
        "group_vars/all/security.yml",
        "group_vars/all/users.yml",
        "group_vars/production/main.yml",
        "group_vars/production/domains.yml",
        "group_vars/production/secrets.yml",
    }
    for rel in expected_tracked:
        assert (dest / rel).is_file(), f"missing {rel}"

    # Zero-friction first deploy: access_gateway is none
    assert "access_gateway: none" in (dest / "group_vars" / "all" / "access_gateway.yml").read_text()
    assert 'letsencrypt_email: "ops@example.org"' in (
        dest / "group_vars" / "production" / "domains.yml"
    ).read_text()

    # Random .vault_pass with 0600 permissions, gitignored and NEVER committed
    vault_pass = dest / ".vault_pass"
    assert vault_pass.is_file()
    assert stat.S_IMODE(vault_pass.stat().st_mode) == 0o600
    assert len(vault_pass.read_text().strip()) >= 32

    committed = set(_git(dest, "ls-tree", "-r", "--name-only", "HEAD").split())
    assert committed == expected_tracked
    assert ".vault_pass" not in committed
    assert _git(dest, "status", "--porcelain") == ""

    # secrets.yml was encrypted with ansible-vault and opens with .vault_pass
    secrets_text = (dest / "group_vars" / "production" / "secrets.yml").read_text()
    assert secrets_text.lstrip().startswith("$ANSIBLE_VAULT")

    # Ready to compile & validate
    compile_res = runner.invoke(cli.app, ["--fleet", str(dest), "compile"])
    assert compile_res.exit_code == 0, compile_res.output

    val_res = runner.invoke(cli.app, ["--fleet", str(dest), "validate", "--env", "production"])
    assert val_res.exit_code == 0, val_res.output


def test_fleet_init_scaffold_json_output(isolated_home: Path) -> None:
    result = runner.invoke(cli.app, ["--json", "fleet", "init", "jdemo", "--scaffold"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)["data"]
    assert data["name"] == "jdemo"
    assert data["scaffolded"] is True
    assert data["encrypted_secrets"] is True


def test_fleet_init_scaffold_rejects_from(isolated_home: Path) -> None:
    result = runner.invoke(
        cli.app, ["fleet", "init", "bad", "--from", "https://example.com/repo.git", "--scaffold"]
    )
    assert result.exit_code != 0
    assert "cannot be combined" in str(result.exception)


def test_fleet_init_scaffold_warns_when_vault_encrypt_unavailable(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fleet_cmd, "_encrypt_secrets", lambda s, vp: False)
    result = runner.invoke(cli.app, ["fleet", "init", "noenc", "--scaffold"])
    assert result.exit_code == 0, result.output
    assert "bay vault encrypt production" in " ".join(result.output.split())
    dest = isolated_home / ".config" / "bay" / "fleets" / "noenc"
    assert "secrets: {}" in (dest / "group_vars" / "production" / "secrets.yml").read_text()


def test_example_v2_fleet_and_whoami_toml_are_schema_valid() -> None:
    fleet_path = _REPO_ROOT / "example" / "bay.fleet.toml"
    assert fleet_path.is_file()
    fleet_doc = tomllib.loads(fleet_path.read_text())
    assert fleet.validate_fleet(fleet_doc) == []

    whoami_path = _REPO_ROOT / "example" / "projects" / "whoami" / "bay.toml"
    assert whoami_path.is_file()
    assert bay_toml.validate_file(whoami_path) == []
    whoami_doc = tomllib.loads(whoami_path.read_text())
    assert whoami_doc["fleet"] == fleet_doc["name"]
    assert whoami_doc["deploy"]["production"]["box"] in fleet_doc["boxes"]
