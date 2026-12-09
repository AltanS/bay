"""The backup S3 values fall back to the shared S3_* secrets in the vault.

docs/backups.md tells the operator to put S3_ENDPOINT, S3_BUCKET,
S3_ACCESS_KEY_ID and S3_SECRET_ACCESS_KEY in the `secrets:` dict and says the
backup role falls back to them. The role read a top-level S3_* var instead,
and `bay validate` wanted secrets.backup_s3_*, so a vault laid out as the
docs say failed validation and gave the role empty credentials.
"""

from __future__ import annotations

from pathlib import Path

import jinja2
import pytest
import yaml

from bay_cli.commands import validate as v

ROOT = Path(__file__).resolve().parent.parent
KEYS = {
    "endpoint": "S3_ENDPOINT",
    "bucket": "S3_BUCKET",
    "access_key_id": "S3_ACCESS_KEY_ID",
    "secret_access_key": "S3_SECRET_ACCESS_KEY",
}


def _render(expr: str, **ctx: object) -> str:
    env = jinja2.Environment(undefined=jinja2.ChainableUndefined)
    return env.from_string(expr).render(**ctx)


def _role_defaults() -> dict[str, str]:
    return yaml.safe_load((ROOT / "roles/backup/defaults/main.yml").read_text())


def _restore_vars() -> dict[str, str]:
    plays = yaml.safe_load((ROOT / "restore.yml").read_text())
    return next(p["vars"] for p in plays if "_backup_s3_endpoint" in (p.get("vars") or {}))


@pytest.mark.parametrize("key,shared", sorted(KEYS.items()))
@pytest.mark.parametrize("source", ["role", "restore"])
def test_the_shared_secret_fills_the_backup_value(source: str, key: str, shared: str) -> None:
    exprs = _role_defaults() if source == "role" else _restore_vars()
    name = f"backup_s3_{key}" if source == "role" else f"_backup_s3_{key}"
    expr = exprs[name]
    assert _render(expr, secrets={shared: "shared"}) == "shared"
    assert _render(expr, secrets={shared: "shared", f"backup_s3_{key}": "own"}) == "own"
    assert _render(expr, secrets={}, **{shared: "top"}) == "top"
    assert _render(expr, secrets={}) == ""


def _provision_bucket_expr() -> str:
    text = (ROOT / "provision.yml").read_text()
    line = next(l for l in text.splitlines() if "secrets.backup_s3_bucket" in l)
    return "{{ " + line.split("when:", 1)[1].strip().removesuffix("| length > 0").strip() + " }}"


def _exprs() -> list[tuple[str, str, str]]:
    """(where, expression, shared name) of every S3 lookup."""
    out = []
    for key, shared in sorted(KEYS.items()):
        out.append(("role", _role_defaults()[f"backup_s3_{key}"], shared))
        out.append(("restore", _restore_vars()[f"_backup_s3_{key}"], shared))
    out.append(("provision", _provision_bucket_expr(), "S3_BUCKET"))
    return out


@pytest.mark.parametrize("where,expr,shared", _exprs(), ids=lambda x: x if len(str(x)) < 30 else "expr")
def test_the_s3_lookup_order_is_backup_then_top_level_then_shared(where, expr, shared) -> None:
    own = "backup_s3_" + {v: k for k, v in KEYS.items()}[shared]
    # Level 1: secrets.backup_s3_* wins over both others.
    assert _render(expr, secrets={own: "own", shared: "shared"}, **{shared: "top"}) == "own"
    # Level 2: a top-level S3_* var wins over secrets.S3_*.
    assert _render(expr, secrets={shared: "shared"}, **{shared: "top"}) == "top"
    # Level 3: the shared secrets.S3_* last.
    assert _render(expr, secrets={shared: "shared"}) == "shared"
    assert _render(expr, secrets={}) == ""


def _run_validator(vault: dict[str, str]) -> v.ValidationResult:
    result = v.ValidationResult()
    services = {"accessories": {"db": {"image": "postgres:17", "backup": {"method": "pg_dump"}}}}
    parsed = {
        "group_vars/all/main.yml": {"backup_enabled": True},
        "group_vars/production/secrets.yml": {"secrets": vault},
    }
    v._validate_backup_config(services, parsed, result)
    return result


def test_validate_accepts_the_shared_s3_secrets() -> None:
    vault = {shared: "x" for shared in KEYS.values()} | {"backup_restic_password": "p"}
    assert _run_validator(vault).failed == []


def test_validate_still_names_a_missing_s3_value() -> None:
    vault = {"S3_ENDPOINT": "x", "backup_restic_password": "p"}
    failures = _run_validator(vault).failed
    assert any("backup_s3_bucket" in f and "S3_BUCKET" in f for f in failures)
    assert not any("backup_s3_endpoint" in f for f in failures)
