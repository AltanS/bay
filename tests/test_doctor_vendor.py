"""Tests for `bay doctor`'s `vendor/` (Galaxy dependencies) check."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from bay_cli import cli
from bay_cli.commands.doctor import Report, _check_vendor

runner = CliRunner()


def test_check_vendor_ok_when_roles_and_collections_populated(tmp_path: Path) -> None:
    (tmp_path / "vendor" / "roles" / "geerlingguy.docker").mkdir(parents=True)
    (tmp_path / "vendor" / "collections" / "ansible_collections" / "community").mkdir(parents=True)

    report = Report(as_json=True)
    _check_vendor(report, framework_root=tmp_path)

    assert len(report.lines) == 1
    line = report.lines[0]
    assert line.check == "Galaxy deps"
    assert line.status == "ok"
    assert "vendor/roles (1)" in line.detail


def test_check_vendor_warns_when_both_missing_or_only_gitkeep(tmp_path: Path) -> None:
    (tmp_path / "vendor" / "roles").mkdir(parents=True)
    (tmp_path / "vendor" / "roles" / ".gitkeep").write_text("")

    report = Report(as_json=True)
    _check_vendor(report, framework_root=tmp_path)

    line = report.lines[0]
    assert line.check == "Galaxy deps"
    assert line.status == "warn"
    assert "vendor/roles and vendor/collections" in line.detail
    assert "bootstrap.sh" in line.detail
    assert "make install" in line.detail


def test_check_vendor_names_only_the_missing_half(tmp_path: Path) -> None:
    (tmp_path / "vendor" / "roles" / "geerlingguy.git").mkdir(parents=True)

    report = Report(as_json=True)
    _check_vendor(report, framework_root=tmp_path)

    line = report.lines[0]
    assert line.status == "warn"
    assert "vendor/collections" in line.detail
    assert "vendor/roles" not in line.detail


def test_doctor_json_includes_galaxy_deps_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("BAY_FLEET", raising=False)
    monkeypatch.delenv("BAY_FLEET_NAME", raising=False)

    fleet = tmp_path / "fleet"
    fleet.mkdir()
    (fleet / "bay.fleet.toml").write_text(
        'name = "demo"\nformat = 2\ndefault_box = "main"\ndefault_domain = "example.com"\n'
        '[boxes.main]\nenv = "production"\n'
    )
    subprocess.run(
        ["git", "-c", "user.email=t@example.test", "-c", "user.name=t", "init", "-q", str(fleet)],
        check=True,
    )
    subprocess.run(["git", "-C", str(fleet), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@example.test", "-c", "user.name=t", "-C", str(fleet), "commit", "-q", "-m", "init"],
        check=True,
    )

    res = runner.invoke(cli.app, ["--fleet", str(fleet), "doctor", "--json", "--no-remote"])
    doc = json.loads(res.stdout)
    checks = {line["check"]: line for line in doc["lines"]}
    assert "Galaxy deps" in checks
    assert checks["Galaxy deps"]["status"] in ("ok", "warn")
