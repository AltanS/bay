"""Tests for `bay_cli.project_init.init_project(..., local=True)` on local-only repos."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from bay_cli import bay_toml, lockfile, reposource
from bay_cli.context import Context
from bay_cli.errors import BayError
from bay_cli.project_init import init_project

_GIT = ["git", "-c", "user.email=t@example.test", "-c", "user.name=t"]


def _git(path: Path, *args: str) -> str:
    out = subprocess.run([*_GIT, "-C", str(path), *args], check=True, capture_output=True, text=True)
    return out.stdout.strip()


def _make_fleet(tmp_path: Path) -> Context:
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir()
    (fleet_dir / "bay.fleet.toml").write_text(
        'name = "demo"\nformat = 2\ndefault_box = "main"\ndefault_domain = "example.com"\n'
        'primary_env = "production"\n\n[boxes.main]\nenv = "production"\n'
    )
    (fleet_dir / ".gitignore").write_text(".bay-cache/\n.vault_pass\n")
    _git(fleet_dir, "init", "-q", "-b", "main")
    _git(fleet_dir, "add", "-A")
    _git(fleet_dir, "commit", "-q", "-m", "fleet init")
    return Context._from_fleet_path(fleet_dir, "test")


def _make_local_repo(tmp_path: Path, name: str = "myapp", *, origin: str | None = None) -> Path:
    repo = tmp_path / name
    repo.mkdir()
    (repo / "Dockerfile").write_text("FROM alpine\nEXPOSE 8080\n")
    _git(repo, "init", "-q", "-b", "main")
    if origin:
        _git(repo, "remote", "add", "origin", origin)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo


def test_init_project_without_origin_fails_by_default_and_hints_local(tmp_path: Path) -> None:
    cx = _make_fleet(tmp_path)
    repo = _make_local_repo(tmp_path)

    with pytest.raises(BayError) as exc_info:
        init_project(cx, repo)

    assert "no origin remote" in str(exc_info.value)
    assert "--local" in (exc_info.value.hint or "")
    assert not lockfile.lock_path(cx.fleet_root, "myapp").exists()


def test_init_project_local_true_drafts_and_registers_file_uri(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@example.test")

    cx = _make_fleet(tmp_path)
    repo = _make_local_repo(tmp_path)

    result = init_project(cx, repo, local=True)

    assert result["drafted"] is True
    assert result["local"] is True
    assert result["repo"] == repo.resolve().as_uri()
    assert any("no origin remote" in w and "this machine only" in w for w in result["warnings"])

    toml_file = repo / "bay.toml"
    assert toml_file.is_file()
    assert bay_toml.validate_file(toml_file) == []

    lock = lockfile.read(lockfile.lock_path(cx.fleet_root, "myapp"))
    assert lock is not None
    assert lock["repo"] == repo.resolve().as_uri()

    # After committing bay.toml, the fleet cache can mirror the local file:// repo cleanly
    _git(repo, "add", "bay.toml")
    _git(repo, "commit", "-q", "-m", "add bay.toml")
    cache_path, problem = reposource.ensure_cache(cx.fleet_root, lock["repo"], fetch=True)
    assert problem is None
    assert cache_path is not None and (cache_path / "HEAD").is_file()


def test_init_project_local_true_registers_existing_bay_toml_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@example.test")

    cx = _make_fleet(tmp_path)
    repo = _make_local_repo(tmp_path, "existing-app")
    original = (
        'name = "existing-app"\n'
        'fleet = "demo"\n'
        'image = "traefik/whoami:latest"\n'
        "port = 80\n\n"
        "[access]\n"
        'mode = "public"\n\n'
        "[deploy.production]\n"
        'box = "main"\n'
        'domain = "existing.example.com"\n'
    )
    (repo / "bay.toml").write_text(original)
    _git(repo, "add", "bay.toml")
    _git(repo, "commit", "-q", "-m", "add bay.toml")

    result = init_project(cx, repo, local=True)
    assert result["drafted"] is False
    assert result["local"] is True
    assert result["repo"] == repo.resolve().as_uri()
    assert (repo / "bay.toml").read_text() == original
    assert any("this machine only" in w for w in result["warnings"])


def test_init_project_local_true_still_prefers_origin_when_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@example.test")

    cx = _make_fleet(tmp_path)
    origin = "git@example.com:acme/myapp.git"
    repo = _make_local_repo(tmp_path, origin=origin)

    result = init_project(cx, repo, local=True)
    assert result["local"] is False
    assert result["repo"] == origin
    assert not any("this machine only" in w for w in result["warnings"])
