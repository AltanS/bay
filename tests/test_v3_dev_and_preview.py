"""Tests for Bay v3 local dev twin (``bay dev``) and ephemeral PR previews (``bay preview``)."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import typer
from typer.testing import CliRunner

from bay_cli.commands import v3_cmd
from bay_cli.v3_control import KEYS_PRIVATE_DIR, init_v3_keys
from bay_cli.v3_dev import (
    build_preview_manifest,
    preview_container_name,
    preview_db_name,
    preview_domain,
    render_dev_compose,
    teardown_preview_manifest,
    write_dev_compose,
)
from bay_spec import decrypt_secrets_for_box, verify_manifest


def _write_sample_project_and_fleet(tmp_path: Path) -> tuple[Path, Path]:
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir(parents=True)
    (fleet_dir / "bay.fleet.toml").write_text(
        """
name = "acme"
format = 2
default_box = "eu1"
default_domain = "example.com"

[boxes.eu1]
env = "prod"
tailnet_ip = "100.64.0.21"

[boxes.preview1]
env = "preview"
tailnet_ip = "100.64.0.22"

[resources.postgres]
kind = "postgres"
box = "eu1"
image = "postgres:17-alpine"
port = 5432

[resources.redis]
kind = "redis"
box = "eu1"
image = "redis:7.4-alpine"
port = 6379
""",
        encoding="utf-8",
    )

    app_dir = tmp_path / "myapp"
    app_dir.mkdir(parents=True)
    (app_dir / "bay.toml").write_text(
        """
name = "shop"
fleet = "acme"
port = 8080
health = "/healthz"
release = ["python", "manage.py", "migrate"]
secrets = ["STRIPE_KEY"]

[build]
context = "."
dockerfile = "Dockerfile.prod"

[access]
mode = "public"

[env]
LOG_LEVEL = "debug"

[needs.postgres]
env = "PRIMARY_DB_URL"

[needs.redis]

[[mounts]]
volume = "uploads"
path = "/var/uploads"

[[mounts]]
from = "config/app.conf"
path = "/etc/shop/app.conf"

[services.worker]
inherit = true
command = "celery -A shop worker"
needs = ["postgres", "redis"]

[deploy.prod]
domain = "shop.example.com"
""",
        encoding="utf-8",
    )

    # Also mirror into fleet/projects/shop/bay.toml for preview tests
    fleet_proj = fleet_dir / "projects" / "shop"
    fleet_proj.mkdir(parents=True)
    (fleet_proj / "bay.toml").write_text(
        (app_dir / "bay.toml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    return app_dir, fleet_dir


def test_render_dev_compose_matches_fleet_resources_and_release(tmp_path: Path) -> None:
    app_dir, fleet_dir = _write_sample_project_and_fleet(tmp_path)

    rendered = render_dev_compose(app_dir / "bay.toml", fleet_dir=fleet_dir)
    assert rendered["ok"] is True
    assert rendered["project"] == "shop"
    assert set(rendered["needs"]) == {"postgres", "redis"}
    assert rendered["release_command"] == ["python", "manage.py", "migrate"]

    services = rendered["compose"]["services"]
    assert "shop" in services
    assert "shop-worker" in services
    assert "postgres" in services
    assert "redis" in services
    assert "release" in services

    # Matches fleet production Postgres & Redis images
    assert services["postgres"]["image"] == "postgres:17-alpine"
    assert services["redis"]["image"] == "redis:7.4-alpine"

    # Custom [needs.postgres] env name + Redis URL + placeholder secret wired
    app_env = services["shop"]["environment"]
    assert app_env["PRIMARY_DB_URL"].startswith("postgresql://shop:")
    assert app_env["REDIS_URL"] == "redis://redis:6379/0"
    assert app_env["STRIPE_KEY"] == "dev-stripe_key"
    assert app_env["LOG_LEVEL"] == "debug"

    # App depends on healthy postgres + redis
    assert services["shop"]["depends_on"]["postgres"]["condition"] == "service_healthy"
    assert services["shop"]["depends_on"]["redis"]["condition"] == "service_healthy"
    assert services["shop"]["ports"] == ["127.0.0.1:8080:8080"]
    assert services["shop"]["build"]["dockerfile"] == "Dockerfile.prod"

    # Release service uses profile `release`
    assert services["release"]["profiles"] == ["release"]
    assert services["release"]["command"] == ["python", "manage.py", "migrate"]

    # YAML output is clean and deterministic
    yaml_text = rendered["compose_yaml"]
    assert "services:" in yaml_text
    assert "postgres:17-alpine" in yaml_text
    assert "shop-worker:" in yaml_text

    # write_dev_compose writes both compose.bay-dev.yml and .env.bay-dev
    written = write_dev_compose(app_dir, output_dir=tmp_path / "out", fleet_dir=fleet_dir)
    assert Path(written["compose_path"]).is_file()
    assert Path(written["env_path"]).is_file()
    env_disk = Path(written["env_path"]).read_text(encoding="utf-8")
    assert "PRIMARY_DB_URL=" in env_disk
    assert "REDIS_URL=" in env_disk


def test_build_and_teardown_preview_manifest_isolated_signed_and_sealed(tmp_path: Path) -> None:
    _app_dir, fleet_dir = _write_sample_project_and_fleet(tmp_path)
    keys = init_v3_keys(fleet_dir)
    sign_pub = keys["signing_public_key_b64"]
    preview_priv = (fleet_dir / KEYS_PRIVATE_DIR / "box-preview1.key").read_text(
        encoding="utf-8"
    ).strip()

    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    manifest = build_preview_manifest(
        fleet_dir,
        project="shop",
        pr_number=42,
        image="ghcr.io/example/shop:pr-42",
        base_domain="example.com",
        ttl_hours=48,
        secrets={"STRIPE_KEY": "preview-stripe-secret"},
        now=fixed_now,
    )

    assert manifest.box_name == "preview1"
    assert manifest.env == "preview"
    assert manifest.manifest_id == "preview-shop-pr-42"
    assert verify_manifest(manifest, sign_pub) is True

    # Isolated container name, labels, TTL, DB/schema
    assert len(manifest.containers) == 1
    spec = manifest.containers[0]
    assert spec.name == preview_container_name("shop", 42) == "shop-pr-42"
    assert spec.image == "ghcr.io/example/shop:pr-42"
    assert spec.labels["bay.preview"] == "true"
    assert spec.labels["bay.preview.project"] == "shop"
    assert spec.labels["bay.preview.pr"] == "42"
    assert spec.labels["bay.preview.ttl_hours"] == "48"
    assert spec.labels["bay.preview.expires_at"] == "2026-06-03T12:00:00Z"
    assert spec.labels["bay.preview.db"] == preview_db_name("shop", 42) == "shop_pr_42"
    assert spec.labels["bay.preview.schema"] == "pr_42"

    # Isolated Traefik route pr-42.preview.example.com
    assert len(manifest.traefik_routes) == 1
    route = manifest.traefik_routes[0]
    assert route.domain == preview_domain(42, "example.com") == "pr-42.preview.example.com"
    assert route.service_name == "shop-pr-42"

    # Auto-teardown job present
    assert len(manifest.jobs) == 1
    assert manifest.jobs[0].name == "teardown-shop-pr-42"

    # Secrets sealed for preview1 and isolated DB URL injected
    assert len(manifest.env_files) == 1
    enc = manifest.env_files[0].encrypted_box_payload
    assert enc is not None
    decrypted = decrypt_secrets_for_box(enc, preview_priv, "preview1")
    assert decrypted["STRIPE_KEY"] == "preview-stripe-secret"
    assert decrypted["BAY_PREVIEW_DB"] == "shop_pr_42"
    assert decrypted["BAY_PREVIEW_SCHEMA"] == "pr_42"
    assert "shop_pr_42" in decrypted["PRIMARY_DB_URL"]

    # Teardown removes preview container, env_file, route, and job while keeping others
    other_manifest = build_preview_manifest(
        fleet_dir,
        project="shop",
        pr_number=99,
        image="ghcr.io/example/shop:pr-99",
        base_domain="example.com",
        now=fixed_now,
    )
    combined = replace(
        manifest,
        containers=manifest.containers + other_manifest.containers,
        env_files=manifest.env_files + other_manifest.env_files,
        traefik_routes=manifest.traefik_routes + other_manifest.traefik_routes,
        jobs=manifest.jobs + other_manifest.jobs,
    )
    torndown = teardown_preview_manifest(
        fleet_dir,
        project="shop",
        pr_number=42,
        existing_manifest=combined,
        now=fixed_now,
    )
    assert verify_manifest(torndown, sign_pub) is True
    assert [c.name for c in torndown.containers] == ["shop-pr-99"]
    assert [r.domain for r in torndown.traefik_routes] == ["pr-99.preview.example.com"]
    assert [j.name for j in torndown.jobs] == ["teardown-shop-pr-99"]

    # Standalone teardown (no existing_manifest) emits clean empty manifest
    standalone = teardown_preview_manifest(fleet_dir, project="shop", pr_number=42)
    assert standalone.containers == ()
    assert standalone.traefik_routes == ()
    assert verify_manifest(standalone, sign_pub) is True


def test_dev_and_preview_cli_commands(tmp_path: Path) -> None:
    app_dir, fleet_dir = _write_sample_project_and_fleet(tmp_path)

    root_app = typer.Typer()
    root_app.command("dev")(v3_cmd.dev_cmd)
    root_app.add_typer(v3_cmd.preview_app, name="preview")
    runner = CliRunner()

    # bay dev --write-compose --json
    out_dir = tmp_path / "dev-out"
    res_dev = runner.invoke(
        root_app,
        [
            "dev",
            "--path",
            str(app_dir),
            "--fleet",
            str(fleet_dir),
            "--write-compose",
            "--out-dir",
            str(out_dir),
            "--json",
        ],
    )
    assert res_dev.exit_code == 0, res_dev.output
    dev_data = json.loads(res_dev.stdout)
    assert dev_data["ok"] is True
    assert (out_dir / "compose.bay-dev.yml").is_file()

    # bay preview up 7 --json
    res_up = runner.invoke(
        root_app,
        [
            "preview",
            "up",
            "7",
            "--project",
            "shop",
            "--image",
            "ghcr.io/example/shop:pr-7",
            "--domain",
            "example.com",
            "--fleet",
            str(fleet_dir),
            "--json",
        ],
    )
    assert res_up.exit_code == 0, res_up.output
    up_data = json.loads(res_up.stdout)
    assert up_data["ok"] is True
    assert up_data["domain"] == "pr-7.preview.example.com"

    # bay preview down 7 --json
    res_down = runner.invoke(
        root_app,
        [
            "preview",
            "down",
            "7",
            "--project",
            "shop",
            "--domain",
            "example.com",
            "--fleet",
            str(fleet_dir),
            "--json",
        ],
    )
    assert res_down.exit_code == 0, res_down.output
    down_data = json.loads(res_down.stdout)
    assert down_data["ok"] is True
    assert down_data["targets"]["container"] == "shop-pr-7"
    assert down_data["targets"]["database"] == "shop_pr_7"
