"""SKILL.md must stay in sync with the CLI and the doc index.

SKILL.md is what an agent reads to learn this framework; a stale command tree
in it is worse than no command tree, because it reads as authoritative. The
generated blocks are therefore checked the same way the alert table is: run
the generator, assert no diff.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SKILL = _REPO_ROOT / "SKILL.md"


def test_skill_md_exists_with_frontmatter():
    text = _SKILL.read_text()
    assert text.startswith("---\n"), "SKILL.md needs YAML frontmatter"
    frontmatter = text.split("---\n", 2)[1]
    assert "name: bay" in frontmatter
    assert "description:" in frontmatter


def test_skill_md_is_in_sync_with_the_cli():
    """--check compares in memory, so verifying never writes to the tree.

    --frozen because a plain `uv run` may re-resolve dependencies, and an
    environment failure that reads as documentation drift wastes an
    afternoon.
    """
    result = subprocess.run(
        ["uv", "run", "--frozen", "python", "scripts/gen_skill.py", "--check"],
        cwd=_REPO_ROOT, capture_output=True, text=True,
    )
    assert result.returncode == 0, (
        f"{result.stdout}{result.stderr}\n"
        "SKILL.md is out of sync with the CLI or docs/README.md. "
        "Run `make docs-skill` and commit the result."
    )


def test_skill_md_covers_the_top_level_commands():
    """A generator that silently emitted an empty tree would still be 'in sync'."""
    text = _SKILL.read_text(encoding="utf-8")
    for command in (
        "deploy",
        "provision",
        "validate",
        "vault edit",
        "gateway enroll",
        "plan",
        "up",
        "v3 plan",
        "v3 up",
        "mcp",
        "dev",
        "preview up",
        "migrate status",
        "skill install",
        "fleet init",
        "host upgrade",
        "backup status",
        "alerts list",
    ):
        assert f"`bay {command}" in text, f"{command} missing from SKILL.md"


def test_skill_md_doc_references_exist_on_disk():
    """Every `docs/<path>.md` mentioned in SKILL.md must exist on disk."""
    text = _SKILL.read_text(encoding="utf-8")
    refs = sorted(set(re.findall(r"`(docs/[A-Za-z0-9_./-]+\.md)`", text)))
    missing = [ref for ref in refs if not (_REPO_ROOT / ref).is_file()]
    assert not missing, f"SKILL.md references missing doc(s): {missing}"


def test_generated_summaries_carry_no_source_comments():
    """Docstrings carry `# kept-argo:`-style tags; SKILL.md ships to consumers.

    One of these leaked into the first cut of the file, so the stripping is
    asserted rather than assumed.
    """
    generated = _SKILL.read_text().split("BEGIN GENERATED CLI REFERENCE")[1]
    offenders = [
        line for line in generated.splitlines()
        if line.startswith("- `bay") and " # " in line
    ]
    assert not offenders, f"source comments leaked into SKILL.md: {offenders}"


def test_doc_map_fails_loud_on_an_unindexed_doc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The silent-skip failure mode this guard exists to prevent, seen going red.

    A doc added to docs/ but never linked from docs/README.md used to vanish
    from the map with a green regeneration. Runs in tmp_path so parallel xdist
    workers never race on the real docs/ directory.
    """
    import importlib.util

    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    (docs_dir / "README.md").write_text(
        "# Docs\n\n## Start\n\n| Doc | What |\n|---|---|\n| [a.md](a.md) | A. |\n",
        encoding="utf-8",
    )
    (docs_dir / "a.md").write_text("# A\n", encoding="utf-8")
    (docs_dir / "zz-unindexed-guard-probe.md").write_text("# probe\n", encoding="utf-8")

    spec = importlib.util.spec_from_file_location("gen_skill_probe", _REPO_ROOT / "scripts" / "gen_skill.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "DOCS_README", docs_dir / "README.md")

    with pytest.raises(SystemExit) as excinfo:
        mod.render_doc_map()
    assert "zz-unindexed-guard-probe" in str(excinfo.value)


def test_skill_flag_prints_the_file():
    result = subprocess.run(
        ["uv", "run", "--frozen", "bay", "--skill"],
        cwd=_REPO_ROOT, capture_output=True, text=True, check=True,
    )
    assert result.stdout == _SKILL.read_text()
