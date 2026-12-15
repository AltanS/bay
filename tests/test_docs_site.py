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


def test_rewrite_md_links_handles_dotfiles_code_links_and_fragments() -> None:
    valid = {"README.md", "architecture.md", "adr/001-docker-run-over-compose.md"}
    out = site_builder.rewrite_md_links(
        '<a href="../.github/pull_request_template.md">pr</a> '
        '<a href="../src/bayd/server.py#L156">srv</a> '
        '<a href="../roles/bayd/">role</a> '
        '<a href="architecture.md#layer-split">arch</a>',
        "README.md",
        valid,
    )
    assert (
        'href="https://github.com/AltanS/bay/blob/main/.github/pull_request_template.md"'
        in out
    )
    assert 'href="https://github.com/AltanS/bay/blob/main/src/bayd/server.py#L156"' in out
    assert 'href="https://github.com/AltanS/bay/blob/main/roles/bayd"' in out
    assert 'href="architecture/#layer-split"' in out


def test_rewrite_md_links_validates_repo_code_links_when_root_supplied() -> None:
    import pytest

    valid = {"README.md"}
    out = site_builder.rewrite_md_links(
        '<a href="../src/bayd/server.py#L10">srv</a> <a href="../roles/bayd/">dir</a>',
        "README.md",
        valid,
        repo_root=ROOT,
    )
    assert 'href="https://github.com/AltanS/bay/blob/main/src/bayd/server.py#L10"' in out
    assert 'href="https://github.com/AltanS/bay/tree/main/roles/bayd"' in out

    with pytest.raises(ValueError, match="broken code link"):
        site_builder.rewrite_md_links(
            '<a href="../src/does_not_exist.py">bad</a>',
            "README.md",
            valid,
            repo_root=ROOT,
        )


def test_all_internal_markdown_and_code_links_resolve() -> None:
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
            resolved = posixpath.normpath(posixpath.join(cur_dir, target))
            if resolved.startswith(".."):
                rel_repo = re.sub(r"^(?:\.\./)+", "", resolved)
                if not (ROOT / rel_repo).exists():
                    broken.append(f"{rel} -> {href} (missing repo path: {rel_repo})")
                continue
            if not target.endswith(".md"):
                continue
            if resolved not in on_disk:
                broken.append(f"{rel} -> {href} ({resolved})")
    assert not broken, f"Broken internal doc/code links: {broken}"


def test_publish_schemas_writes_versioned_and_latest_with_manifest(tmp_path: Path) -> None:
    version = site_builder.read_version()
    manifest = site_builder.publish_schemas(tmp_path, version)
    assert manifest["version"] == version

    schemas_src = ROOT / "src" / "bay_cli" / "schemas"
    for filename in site_builder.PUBLISHED_SCHEMAS:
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


def test_publish_agent_bundle_writes_llms_and_raw_mirrors(tmp_path: Path) -> None:
    nav = site_builder.load_nav_from_readme(DOCS)
    version = site_builder.read_version()
    site_builder.publish_agent_bundle(tmp_path, version, nav, docs_dir=DOCS, repo_root=ROOT)
    llms = (tmp_path / "llms.txt").read_text(encoding="utf-8")
    llms_full = (tmp_path / "llms-full.txt").read_text(encoding="utf-8")
    assert "llms-full.txt" in llms
    assert "raw/SKILL.md" in llms
    assert (tmp_path / "raw" / "SKILL.md").is_file()
    assert (tmp_path / "raw" / "reference-v3.md").is_file()
    assert "<!-- SOURCE: SKILL.md -->" in llms_full
    assert "<!-- SOURCE: docs/reference-v3.md -->" in llms_full


def test_generated_reference_docs_are_up_to_date() -> None:
    import subprocess

    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "gen_reference_docs.py"), "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"Generated reference docs are stale — run `make docs-ref`.\n{result.stderr}"
    )


def test_slug_base_matches_github_and_docs_toc_rules() -> None:
    assert site_builder.slug_base("Build & Push Pipeline") == "build--push-pipeline"
    assert site_builder.slug_base("bay_fleet.toml (2.1)") == "bay_fleettoml-21"
    assert site_builder.slug_base("1.5 Tailnet Route") == "15-tailnet-route"


def test_transform_callouts_renders_github_alerts() -> None:
    html_in = (
        "<blockquote>\n"
        "<p>[!WARNING]\nWatch out for port binds.</p>\n"
        "</blockquote>\n"
        "<blockquote>\n"
        "<p>Plain blockquote stays untouched.</p>\n"
        "</blockquote>"
    )
    out = site_builder._transform_callouts(html_in)
    assert '<aside class="callout callout-warning" aria-label="Warning">' in out
    assert "Watch out for port binds." in out
    assert "[!WARNING]" not in out
    assert "<blockquote>\n<p>Plain blockquote stays untouched.</p>\n</blockquote>" in out


def test_validate_rendered_fragments_passes_and_catches_broken() -> None:
    import pytest

    page_ids = {
        "README.md": {"glossary"},
        "install.md": {"quick-start", "harnesses"},
    }
    good = {
        "README.md": '<a href="install/#quick-start">go</a>',
        "install.md": '<a href="#harnesses">h</a> <a href="../#glossary">g</a>',
    }
    site_builder.validate_rendered_fragments(page_ids, good)

    bad = {
        "README.md": '<a href="install/#nonexistent">broken</a>',
        "install.md": "",
    }
    with pytest.raises(ValueError, match="missing #nonexistent in install.md"):
        site_builder.validate_rendered_fragments(page_ids, bad)


def test_extract_search_entries_splits_by_headings() -> None:
    body = (
        "<h1>Install Bay</h1>"
        "<p>Intro paragraph about bay.</p>"
        '<h2 id="quick-start">Quick Start<a class="anchor" href="#quick-start">#</a></h2>'
        "<p>Run bootstrap script.</p>"
        '<h3 id="linux">Linux<a class="anchor" href="#linux">#</a></h3>'
        "<p>Debian and Ubuntu.</p>"
    )
    entries = site_builder.extract_search_entries("install.md", "Install Bay", "Start Here", body)
    assert [e["u"] for e in entries] == [
        "install/",
        "install/#quick-start",
        "install/#linux",
    ]
    assert entries[1]["h"] == "Quick Start"
    assert "#" not in entries[1]["h"]
    assert "bootstrap" in entries[1]["b"]


def test_build_site_end_to_end_outputs_assets_search_and_clean_html(tmp_path: Path) -> None:
    count = site_builder.build_site(tmp_path, docs_dir=DOCS)
    assert count == len(list(DOCS.rglob("*.md")))

    # Core static site artifacts
    for rel in (
        ".nojekyll",
        "index.html",
        "404.html",
        "sitemap.xml",
        "search-index.json",
        "llms.txt",
        "llms-full.txt",
        "raw/SKILL.md",
        "schemas/latest/manifest.json",
        "assets/style.css",
        "assets/app.js",
        "assets/favicon.svg",
    ):
        assert (tmp_path / rel).is_file(), f"Missing generated file: {rel}"

    # Search index contains valid non-empty records
    search_index = json.loads((tmp_path / "search-index.json").read_text(encoding="utf-8"))
    assert len(search_index) > 100
    assert all({"t", "s", "h", "u", "b"} <= set(rec) for rec in search_index)

    # Rendered pages have no raw fenced markdown leakage and include key UX components
    for html_file in tmp_path.rglob("index.html"):
        text = html_file.read_text(encoding="utf-8")
        assert "<p>```" not in text, f"Leaked code fence in {html_file}"
        assert 'data-open-search' in text
        assert 'id="theme-toggle"' in text

    crowdsec_html = (tmp_path / "crowdsec" / "index.html").read_text(encoding="utf-8")
    assert 'class="callout callout-note"' in crowdsec_html
    assert 'class="code-block"' in crowdsec_html
    assert 'class="copy-btn"' in crowdsec_html
    assert 'class="toc-rail"' in crowdsec_html

    arch_html = (tmp_path / "architecture" / "index.html").read_text(encoding="utf-8")
    assert 'class="mermaid-wrap"' in arch_html
    assert "mermaid@11" in arch_html
