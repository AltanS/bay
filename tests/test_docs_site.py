"""Tests for scripts/build_docs_site.py (static GitHub Pages docs builder)."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import posixpath
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
SCRIPT = ROOT / "scripts" / "build_docs_site.py"

_spec = importlib.util.spec_from_file_location("build_docs_site", SCRIPT)
assert _spec and _spec.loader
site_builder = importlib.util.module_from_spec(_spec)
sys.modules["build_docs_site"] = site_builder
_spec.loader.exec_module(site_builder)

_MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")


def test_nav_matches_all_docs_on_disk() -> None:
    nav = site_builder.load_nav_from_readme(DOCS)
    listed = {rel for _, items in nav for rel, _ in items}
    on_disk = {p.relative_to(DOCS).as_posix() for p in DOCS.rglob("*.md")}
    assert listed == on_disk


def test_rel_href_nested_and_root() -> None:
    assert site_builder.rel_href("README.md", "architecture.md") == "architecture/"
    assert site_builder.rel_href("architecture.md", "README.md") == "../"
    assert site_builder.rel_href("architecture.md", "security.md") == "../security/"
    assert (
        site_builder.rel_href("adr/001-docker-run-over-compose.md", "README.md")
        == "../../"
    )
    assert (
        site_builder.rel_href("adr/001-docker-run-over-compose.md", "architecture.md")
        == "../../architecture/"
    )


def test_rewrite_md_links_handles_dotfiles_and_fragments() -> None:
    valid = {"README.md", "architecture.md", "adr/001-docker-run-over-compose.md"}
    out = site_builder.rewrite_md_links(
        '<a href="../.github/pull_request_template.md">pr</a> '
        '<a href="architecture.md#layer-split">arch</a>',
        "README.md",
        valid,
    )
    assert (
        'href="https://github.com/AltanS/bay/blob/main/.github/pull_request_template.md"'
        in out
    )
    assert 'href="architecture/#layer-split"' in out


def test_all_internal_markdown_links_resolve() -> None:
    on_disk = {p.relative_to(DOCS).as_posix() for p in DOCS.rglob("*.md")}
    broken: list[str] = []
    for doc in sorted(DOCS.rglob("*.md")):
        rel = doc.relative_to(DOCS).as_posix()
        cur_dir = posixpath.dirname(rel)
        text = re.sub(r"```.*?```", "", doc.read_text(encoding="utf-8"), flags=re.DOTALL)
        for href in _MD_LINK_RE.findall(text):
            target = href.split("#", 1)[0]
            if not target or target.startswith(("http://", "https://", "mailto:", "/")):
                continue
            if not target.endswith(".md"):
                continue
            resolved = posixpath.normpath(posixpath.join(cur_dir, target))
            if resolved.startswith(".."):
                continue
            if resolved not in on_disk:
                broken.append(f"{rel} -> {href} ({resolved})")
    assert not broken, f"Broken internal doc links: {broken}"


def test_publish_schemas_writes_versioned_and_latest_with_manifest(tmp_path: Path) -> None:
    version = site_builder.read_version()
    manifest = site_builder.publish_schemas(tmp_path, version)
    assert manifest["version"] == version

    schemas_src = ROOT / "src" / "bay_cli" / "schemas"
    for filename in ("bay_toml.schema.json", "bay_fleet.schema.json"):
        expected_bytes = (schemas_src / filename).read_bytes()
        expected_sha = hashlib.sha256(expected_bytes).hexdigest()

        versioned = tmp_path / "schemas" / version / filename
        latest = tmp_path / "schemas" / "latest" / filename
        assert versioned.read_bytes() == expected_bytes
        assert latest.read_bytes() == expected_bytes

        entry = manifest["schemas"][filename]
        assert entry["sha256"] == expected_sha
        assert entry["path"] == f"schemas/{version}/{filename}"
        assert entry["latest_path"] == f"schemas/latest/{filename}"
        assert entry["raw_url"].endswith(f"/{version}/src/bay_cli/schemas/{filename}")
        assert entry["release_asset_url"].endswith(f"/releases/download/{version}/{filename}")

    v_manifest = json.loads((tmp_path / "schemas" / version / "manifest.json").read_text())
    l_manifest = json.loads((tmp_path / "schemas" / "latest" / "manifest.json").read_text())
    assert v_manifest == manifest
    assert l_manifest == manifest


def test_release_script_attaches_published_schemas() -> None:
    text = (ROOT / "scripts" / "release.sh").read_text(encoding="utf-8")
    assert "src/bay_cli/schemas/bay_toml.schema.json#bay_toml.schema.json" in text
    assert "src/bay_cli/schemas/bay_fleet.schema.json#bay_fleet.schema.json" in text
