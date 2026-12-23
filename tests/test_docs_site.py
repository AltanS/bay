"""Tests for scripts/build_docs_site.py (the Bay website builder)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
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
    assert site_builder.rel_href("README.md", "architecture.md") == "../architecture/"
    assert site_builder.rel_href("architecture.md", "README.md") == "../docs/"
    assert site_builder.rel_root_prefix("README.md") == "../"
    assert site_builder.rel_root_prefix("adr/001-docker-run-over-compose.md") == "../../"
    assert site_builder.rel_href("architecture.md", "security.md") == "../security/"
    assert site_builder.rel_href("adr/001-docker-run-over-compose.md", "README.md") == "../../docs/"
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
    assert 'href="https://github.com/AltanS/bay/blob/main/.github/pull_request_template.md"' in out
    assert 'href="https://github.com/AltanS/bay/blob/main/src/bayd/server.py#L156"' in out
    assert 'href="https://github.com/AltanS/bay/blob/main/roles/bayd"' in out
    assert 'href="../architecture/#layer-split"' in out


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
        "README.md": '<a href="../install/#quick-start">go</a>',
        "install.md": '<a href="#harnesses">h</a> <a href="../docs/#glossary">g</a>',
    }
    site_builder.validate_rendered_fragments(page_ids, good)

    bad = {
        "README.md": '<a href="../install/#nonexistent">broken</a>',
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
        "assets/landing.css",
        "assets/app.js",
        "assets/mermaid.js",
        "assets/favicon.svg",
        "assets/share.png",
        "assets/graphics.css",
        "assets/graphics.js",
        "assets/fonts/funnel-display.woff2",
        "how-it-works/index.html",
        "compare/index.html",
        "docs/index.html",
        "glossary/index.html",
        "glossary.json",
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
        assert "data-open-search" in text
        assert 'id="theme-toggle"' in text

    crowdsec_html = (tmp_path / "crowdsec" / "index.html").read_text(encoding="utf-8")
    assert 'class="callout callout-note"' in crowdsec_html
    assert 'class="code-block"' in crowdsec_html
    assert 'class="copy-btn"' in crowdsec_html
    assert 'class="rail toc-rail"' in crowdsec_html

    arch_html = (tmp_path / "architecture" / "index.html").read_text(encoding="utf-8")
    assert 'class="mermaid-wrap"' in arch_html
    assert "assets/mermaid.js" in arch_html
    assert "assets/mermaid.js" not in crowdsec_html


def test_base_url_reaches_every_absolute_link(tmp_path: Path) -> None:
    site_builder.build_site(tmp_path, docs_dir=DOCS, base_url="https://docs.example.com/")
    for rel in ("index.html", "404.html", "sitemap.xml", "llms.txt", "glossary/index.html"):
        text = (tmp_path / rel).read_text(encoding="utf-8")
        assert "https://docs.example.com/" in text, rel
        assert site_builder.SITE_BASE_URL not in text, rel


def test_glossary_has_one_entry_per_term_with_a_preview(tmp_path: Path) -> None:
    site_builder.build_site(tmp_path, docs_dir=DOCS)
    source = (DOCS / "glossary.md").read_text(encoding="utf-8")
    terms = re.findall(r"^### ", source, re.MULTILINE)
    page = (tmp_path / "glossary" / "index.html").read_text(encoding="utf-8")
    previews = json.loads((tmp_path / "glossary.json").read_text(encoding="utf-8"))
    assert page.count('<div class="term">') == len(terms) == len(previews)
    assert previews["box"]["t"] == "Box"
    assert all(p["d"] for p in previews.values())


def test_hand_written_pages_cannot_link_to_a_missing_page_or_anchor() -> None:
    import pytest

    ids = {"README.md": set(), "install.md": {"quick-start"}}
    site_builder.validate_site_links({"": '<a href="install/#quick-start">ok</a>'}, ids)
    for bad in ('<a href="instal/">x</a>', '<a href="install/#nope">x</a>'):
        with pytest.raises(ValueError, match="Broken link"):
            site_builder.validate_site_links({"": bad}, ids)


def test_comparison_is_complete_and_cites_a_source_for_every_cell() -> None:
    data = site_builder.load_comparison()
    for row in data["rows"]:
        for tool, (text, url) in row["cells"].items():
            assert text.strip(), (row["label"], tool)
            assert url.startswith("../" if tool == "bay" else "https://"), (row["label"], tool, url)


def test_bay_toml_example_on_the_landing_page_is_valid() -> None:
    from bay_cli import bay_toml

    path = ROOT / "website" / "content" / "shop.toml"
    assert bay_toml.validate_file(path) == []


def test_every_font_ships_with_its_license() -> None:
    fonts = sorted((ROOT / "website" / "assets" / "fonts").glob("*.woff2"))
    assert fonts
    for font in fonts:
        text = font.with_name(f"OFL-{font.stem}.txt").read_text(encoding="utf-8")
        assert text.startswith("Copyright"), font.name
        assert "SIL OPEN FONT LICENSE" in text, font.name


def test_icons_share_one_grid_and_take_their_colors_from_the_page() -> None:
    icons = sorted((ROOT / "website" / "icons").glob("*.svg"))
    assert len(icons) > 40
    for path in icons:
        text = path.read_text(encoding="utf-8")
        assert text.startswith('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'), path
        assert not re.search(r"#[0-9a-fA-F]{3,8}|fill=|stroke=", text), path
        assert set(re.findall(r'class="([^"]+)"', text)) <= {
            *("p", "l", "c", "h", "s", "k", "w", "hs"),
            *("hot", "hot lit"),
        }, path
    callouts = [kind.lower() for kind in site_builder.CALLOUT_TITLES]
    for name in [*site_builder.SECTION_ICONS.values(), *callouts]:
        assert site_builder.icon_svg(name)


def test_graphic_stories_use_only_parts_that_are_drawn(tmp_path: Path, monkeypatch) -> None:
    import shutil

    import pytest

    flows = site_builder.load_flows()
    assert set(flows) == {"map", "inside", "swap"}
    assert all(step["say"] for g in flows.values() for f in g["flows"] for step in f["steps"])

    website = tmp_path / "website"
    shutil.copytree(ROOT / "website", website)
    monkeypatch.setattr(site_builder, "WEBSITE", website)
    path = website / "content" / "flows.toml"
    good = path.read_text(encoding="utf-8")
    typo, wrong_key = ('wires = ["git"]', 'wires = ["gti"]'), ('lit = ["fleet"]', 'lid = ["fleet"]')
    for old, new in (typo, wrong_key):
        assert old in good
        path.write_text(good.replace(old, new), encoding="utf-8")
        with pytest.raises(ValueError, match="unknown"):
            site_builder.load_flows()


def test_site_copy_has_no_em_dash() -> None:
    files = [
        *sorted((ROOT / "website").rglob("*.html")),
        *sorted((ROOT / "website").rglob("*.toml")),
        *sorted((ROOT / "website").rglob("*.js")),
    ]
    files.append(DOCS / "glossary.md")
    assert files
    for path in files:
        assert not re.search(r"[\u2013\u2014]|&[mn]dash;", path.read_text(encoding="utf-8")), path


def _plan_example(key: str) -> str:
    """Render one landing page example with the real plan code."""
    from bay_cli import plan as plan_mod

    def service(**changes: object) -> dict[str, object]:
        base: dict[str, object] = {
            "image": "shop",
            "port": 3000,
            "environment": {"LOG_LEVEL": "info"},
            "volumes": ["shop-data:/data"],
        }
        return base | changes

    def steps(new: dict[str, object]) -> list[dict[str, object]]:
        return plan_mod._container_steps("shop", service(), new, project="shop", running={"shop"})

    new_code = plan_mod._step(
        "image",
        "update",
        "safe",
        'the box runs code a81d03b65c2e; bay up deploys 4f2c91e7ab03 (track = "pin")',
        container="shop",
        project="shop",
        source="box",
    )
    plan_id, plan_steps, blockers = {
        "auto": (
            "7c1e90b2d4fa",
            [*steps(service(environment={"LOG_LEVEL": "warn"})), new_code],
            [],
        ),
        "approve": ("b30f6d18e972", steps(service(volumes=["shop_data:/data"])), []),
        "blocked": (
            "e4a7710c5b2f",
            steps(service(environment={"LOG_LEVEL": "info", "STRIPE_KEY": "x"})),
            ["secret SHOP_STRIPE_KEY is missing in the fleet for production (used by shop)"],
        ),
    }[key]
    for number, step in enumerate(plan_steps, 1):
        step["id"] = f"s{number}"
    plan = {
        "plan_id": plan_id,
        "project": "shop",
        "env": "production",
        "box": "eu-1",
        "box_env": "production",
        "wanted": {"commit": "4f2c91e7ab03", "dirty": False},
        "pinned": {"commit": "a81d03b65c2e"},
        "running": {"checked": True, "receipt_sha256": "e09b5d7712ca"},
        "steps": plan_steps,
        "blockers": blockers,
        "notes": [],
        "stale": [],
        "approval": None,
    }
    plan_mod.decide(plan)
    assert plan["verdict"] == key
    return plan_mod.render(plan) + "\n"


def test_plan_examples_on_the_landing_page_match_the_real_renderer() -> None:
    for key, _tab, _say in site_builder.PLAN_EXAMPLES:
        path = ROOT / "website" / "content" / "plans" / f"{key}.txt"
        expected = _plan_example(key)
        if os.environ.get("BAY_UPDATE_PLAN_EXAMPLES") == "1":
            path.write_text(expected, encoding="utf-8")
        assert path.read_text(encoding="utf-8") == expected, (
            f"{path.name} is stale. Run: BAY_UPDATE_PLAN_EXAMPLES=1 uv run pytest "
            "tests/test_docs_site.py -k plan_examples"
        )
