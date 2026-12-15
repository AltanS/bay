"""Tests for v2 TOML rendering of catalog entries (`render_toml_snippet` & `bay service catalog <id> --toml`)."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest
from typer.testing import CliRunner

from bay_cli import bay_toml, cli, fleet
from bay_cli.catalog import load_catalog, render_toml_snippet
from bay_cli.context import package_root

ROOT = package_root()
CATALOG = load_catalog(ROOT, ROOT / "does-not-exist")
runner = CliRunner()

_MINIMAL_FLEET_HEAD = (
    'name = "demo"\n'
    'default_box = "main"\n'
    'default_domain = "example.com"\n'
    "\n"
    "[boxes.main]\n"
    'env = "production"\n'
    "\n"
)


@pytest.mark.parametrize("entry_id", sorted(CATALOG))
def test_render_toml_snippet_is_valid_v2_toml_for_every_catalog_entry(entry_id: str) -> None:
    entry = CATALOG[entry_id]
    snippet = render_toml_snippet(entry)

    if entry.category == "service":
        doc = tomllib.loads(snippet)
        violations = bay_toml.validate(doc)
        assert violations == [], f"{entry_id} invalid bay.toml: {violations}\n{snippet}"
    else:
        doc = tomllib.loads(_MINIMAL_FLEET_HEAD + snippet)
        violations = fleet.validate_fleet(doc)
        assert violations == [], f"{entry_id} invalid bay.fleet.toml resource: {violations}\n{snippet}"


def test_service_toml_details() -> None:
    vw = tomllib.loads(render_toml_snippet(CATALOG["vaultwarden"], fleet="acme", domain="example.org"))
    assert vw["name"] == "vaultwarden"
    assert vw["fleet"] == "acme"
    assert vw["access"]["mode"] == "tailnet"
    assert vw["secrets"] == ["ADMIN_TOKEN"]
    assert vw["deploy"]["production"]["domain"] == "vault.example.org"
    assert vw["mounts"] == [{"volume": "vw_data", "path": "/data"}]

    gatus = tomllib.loads(render_toml_snippet(CATALOG["gatus"]))
    assert gatus["health"] == "/health"
    assert gatus["mounts"] == [{"from": "fleet:gatus/config.yaml", "path": "/config/config.yaml"}]

    n8n = tomllib.loads(render_toml_snippet(CATALOG["n8n"]))
    assert n8n["needs"] == ["postgres"]


def test_accessory_toml_details() -> None:
    pg = tomllib.loads(_MINIMAL_FLEET_HEAD + render_toml_snippet(CATALOG["postgres"]))
    res = pg["resources"]["postgres"]
    assert res["kind"] == "postgres"
    assert res["port"] == 5432
    assert res["expose"] == "loopback"
    assert res["backup"]["method"] == "pg_dump"
    assert res["secrets"] == {"POSTGRES_PASSWORD": "POSTGRES_PASSWORD"}

    maria = tomllib.loads(_MINIMAL_FLEET_HEAD + render_toml_snippet(CATALOG["mariadb"]))
    assert maria["resources"]["mariadb"]["kind"] == "container"
    assert maria["resources"]["mariadb"]["port"] == 3306
    assert maria["resources"]["mariadb"]["backup"]["method"] == "mysql"


def test_cli_service_catalog_toml_outputs_clean_toml(tmp_path: Path) -> None:
    res = runner.invoke(cli.app, ["service", "catalog", "postgres", "--toml"])
    assert res.exit_code == 0, res.output
    doc = tomllib.loads(_MINIMAL_FLEET_HEAD + res.stdout)
    assert fleet.validate_fleet(doc) == []

    # When pointed at a fleet with bay.fleet.toml, service snippet adopts its defaults
    fleet_dir = tmp_path / "myfleet"
    fleet_dir.mkdir()
    (fleet_dir / "bay.fleet.toml").write_text(
        'name = "acme"\ndefault_box = "eu1"\ndefault_domain = "example.org"\n'
        '[boxes.eu1]\nenv = "production"\n'
    )
    svc_res = runner.invoke(
        cli.app, ["--fleet", str(fleet_dir), "service", "catalog", "gatus", "--toml"]
    )
    assert svc_res.exit_code == 0, svc_res.output
    svc_doc = tomllib.loads(svc_res.stdout)
    assert svc_doc["fleet"] == "acme"
    assert svc_doc["deploy"]["production"] == {"box": "eu1", "domain": "status.example.org"}


def test_cli_service_catalog_toml_json_and_errors() -> None:
    json_res = runner.invoke(cli.app, ["--json", "service", "catalog", "redis", "--toml"])
    assert json_res.exit_code == 0, json_res.output
    payload = json.loads(json_res.stdout)["data"]
    assert payload["id"] == "redis"
    assert payload["target_file"] == "bay.fleet.toml"
    assert "[resources.redis]" in payload["toml"]

    missing_id = runner.invoke(cli.app, ["service", "catalog", "--toml"])
    assert missing_id.exit_code != 0
    assert "requires a catalog entry ID" in str(missing_id.exception)

    unknown = runner.invoke(cli.app, ["service", "catalog", "no-such-app", "--toml"])
    assert unknown.exit_code != 0
    assert "postgres" in (unknown.exception.hint or "")
