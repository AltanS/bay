"""Regression tests for the P1 audit of ``bay v3`` and ``bay preview`` (slices S5 and S6).

Every guard here must work with the bayd that boxes run today, so the fake box
answers exactly what that bayd answers, and one test uses the real server.
"""
from __future__ import annotations

import base64
import json
import stat
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import typer
import yaml
from test_v3_control_and_client import running_bayd
from typer.testing import CliRunner

from bay_cli import ansible, v3_control
from bay_cli.commands import v3_cmd
from bay_cli.errors import BayError
from bay_cli.v3_client import BaydClient, BaydClientError
from bay_cli.v3_control import (
    KEYS_PUBLIC_FILE,
    CompileNotes,
    add_signer_key,
    compile_fleet_acl,
    compile_fleet_manifests,
    create_approval_record,
    direct_forensics,
    direct_plan,
    direct_up,
    init_v3_keys,
    resolve_published_key,
    rotate_box_secret,
    verify_approval,
)
from bay_cli.v3_dev import (
    build_preview_manifest,
    dump_compose_yaml,
    preview_domain,
    teardown_preview_manifest,
)
from bay_spec import PolicySpec, generate_box_keypair, generate_signing_keypair
from bay_spec.models import HostManifest
from bay_spec.traefik import compile_traefik_dynamic_config

SECRET = "value-that-must-not-leak"
SCHEMAS = Path(v3_control.__file__).parent / "schemas"


class FakeBox:
    """A bayd with ``running`` containers. It records each call.

    ``drift`` gives the reasons of a container that is not up to date. The live
    routes are the ones of ``live_routes``, or no answer when that is None.
    """

    def __init__(
        self,
        *running: str,
        drift: dict[str, list[str]] | None = None,
        live_routes: dict[str, Any] | None = None,
        routes_fail: bool = False,
    ) -> None:
        self.running = running
        self.drift = drift or {}
        self.live_routes = live_routes if live_routes is not None else {"http": {}}
        self.routes_fail = routes_fail
        self.planned: list[HostManifest] = []
        self.applied: list[HostManifest] = []
        self.calls = 0

    def plan(self, manifest: HostManifest, *, remove_orphans: bool = False) -> dict[str, Any]:
        self.calls += 1
        self.planned.append(manifest)
        rows: list[tuple[str, str, list[str]]] = []
        for spec in manifest.containers:
            if spec.name not in self.running:
                rows.append(("Create", spec.name, ["missing: no container with this name"]))
            elif spec.name in self.drift:
                rows.append(("Recreate", spec.name, self.drift[spec.name]))
            else:
                rows.append(("NoOp", spec.name, []))
        if remove_orphans:
            wanted = {spec.name for spec in manifest.containers}
            rows += [("Remove", name, ["orphan: x"]) for name in self.running if name not in wanted]
        summary: dict[str, int] = {}
        for kind, _name, _reasons in rows:
            summary[kind] = summary.get(kind, 0) + 1
        return {
            "ok": True,
            "actions": [{"kind": kind, "name": name} for kind, name, _ in rows],
            "containers": [
                {"name": name, "action": kind.lower(), "reasons": reasons}
                for kind, name, reasons in rows
            ],
            "summary": summary,
            "is_noop": all(kind == "NoOp" for kind, _, _ in rows),
        }

    def _request_json(self, method: str, path: str) -> dict[str, Any]:
        assert (method, path) == ("GET", "/v1/traefik/config")
        self.calls += 1
        if self.routes_fail:
            raise BaydClientError("no answer")
        return self.live_routes

    def apply(self, manifest: HostManifest, **_kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        self.applied.append(manifest)
        return {"ok": True, "changed": True}


def app(name: str, body: str = "", *, access: str = 'mode = "internal"', deploy: str = "") -> str:
    return (
        f'name = "{name}"\nimage = "ghcr.io/example/{name}:v1"\nport = 8080\n{body}\n'
        f"[access]\n{access}\n\n[deploy.prod]\n{deploy}\n"
    )


ROUTED = {"access": 'mode = "public"', "deploy": 'domain = "app.example.com"'}


@pytest.fixture
def fleet(tmp_path: Path) -> Callable[..., Path]:
    """Write a fleet with one production box and the given ``bay.toml`` files."""

    def _write(extra: str = "", box: str = "", **apps: str) -> Path:
        root = tmp_path / "fleet"
        root.mkdir(exist_ok=True)
        (root / "bay.fleet.toml").write_text(
            'name = "demo-fleet"\nformat = 2\ndefault_box = "eu1"\n\n'
            f'[boxes.eu1]\nenv = "prod"\ntailnet_ip = "192.0.2.11"\n{box}\n{extra}\n',
            encoding="utf-8",
        )
        for name, text in apps.items():
            folder = root / "projects" / name
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "bay.toml").write_text(text, encoding="utf-8")
        return root

    return _write


def up(root: Path, box: FakeBox, **kwargs: Any) -> dict[str, Any]:
    return direct_up(root, "prod", box_clients={"eu1": box}, **kwargs)


def plan(root: Path, box: FakeBox, **kwargs: Any) -> dict[str, Any]:
    return direct_plan(root, "prod", box_clients={"eu1": box}, **kwargs)


def assert_refused(result: dict[str, Any], box: FakeBox, *words: str) -> None:
    assert result["ok"] is False
    assert result["refused"] is True
    assert box.applied == []
    for word in words:
        assert word in result["error"]


def write_lock(root: Path, name: str, **envs: str | None) -> None:
    folder = root / "projects" / name
    folder.mkdir(parents=True, exist_ok=True)
    doc = {"lock_version": 2, "name": name, "envs": {e: {"box": b} for e, b in envs.items()}}
    (folder / "bay.lock").write_text(json.dumps(doc), encoding="utf-8")


def live(root: Path) -> dict[str, Any]:
    """The route table that the box has after an apply of the current files."""
    manifest = compile_fleet_manifests(root, "prod")["eu1"]
    return compile_traefik_dynamic_config(manifest.traefik_routes)


# ── P1-33: volumes ──────────────────────────────────────────────────────────

WITH_VOLUME = '[[mounts]]\nvolume = "data"\npath = "/data"\n'


def test_up_refuses_a_container_that_would_get_other_volumes(fleet: Callable[..., Path]) -> None:
    root = fleet(web=app("web", WITH_VOLUME))
    init_v3_keys(root)
    box = FakeBox("web", drift={"web": ["volumes: the mounts differ"]})
    assert_refused(up(root, box), box, "web", "data:/data")
    planned = plan(root, box)
    assert planned["ok"] is True
    assert any("data:/data" in text for text in planned["warnings"])


def test_up_passes_an_unchanged_or_new_container_with_volumes(fleet: Callable[..., Path]) -> None:
    root = fleet(web=app("web", WITH_VOLUME))
    for box in (FakeBox("web"), FakeBox()):
        assert up(root, box)["ok"] is True
        assert len(box.applied) == 1


def test_only_the_reason_code_counts_as_volume_drift(fleet: Callable[..., Path]) -> None:
    root = fleet(web=app("web", WITH_VOLUME))
    box = FakeBox("web", drift={"web": ["labels: a label names volumes: and mounts"]})
    policy = PolicySpec(auto_allowed_risks=("low", "medium"))
    assert up(root, box, policy=policy)["ok"] is True


def test_a_recreate_without_a_reason_does_not_pass_the_volume_check(
    fleet: Callable[..., Path],
) -> None:
    root = fleet(web=app("web", WITH_VOLUME))
    box = FakeBox("web", drift={"web": []})
    answer = box.plan
    box.plan = lambda *a, **k: {**answer(*a, **k), "containers": []}  # type: ignore[method-assign]
    assert_refused(up(root, box), box, "are not checked")


# ── P1-34: routed apps without Traefik labels ───────────────────────────────


@pytest.mark.parametrize("replicas", ["", "replicas = 2"])
def test_up_refuses_to_create_a_routed_app(fleet: Callable[..., Path], replicas: str) -> None:
    root = fleet(web=app("web", replicas, **ROUTED))
    box = FakeBox()
    assert_refused(up(root, box), box, "web", "Traefik labels")


def test_up_passes_a_routed_app_that_does_not_change(fleet: Callable[..., Path]) -> None:
    root = fleet(web=app("web", **ROUTED))
    box = FakeBox("web", live_routes=live(root))
    assert up(root, box)["ok"] is True


def test_up_passes_a_new_worker_without_a_route(fleet: Callable[..., Path]) -> None:
    root = fleet(web=app("web"))
    assert up(root, FakeBox())["ok"] is True


# ── P1-35: access rules ─────────────────────────────────────────────────────


def routes(root: Path) -> dict[str, str]:
    manifest = compile_fleet_manifests(root, "prod")["eu1"]
    return {route.service_name: route.access for route in manifest.traefik_routes}


def test_a_partial_env_access_block_keeps_the_base_mode(fleet: Callable[..., Path]) -> None:
    deploy = 'domain = "app.example.com"\n[deploy.prod.access]\nallow = ["ops"]'
    root = fleet(web=app("web", access='mode = "tailnet"', deploy=deploy))
    assert routes(root) == {"web": "tailnet"}


def test_an_env_access_block_can_change_the_mode(fleet: Callable[..., Path]) -> None:
    deploy = 'domain = "app.example.com"\n[deploy.prod.access]\nmode = "tailnet"'
    root = fleet(web=app("web", access='mode = "public"', deploy=deploy))
    assert routes(root) == {"web": "tailnet"}


def test_internal_makes_no_route(fleet: Callable[..., Path]) -> None:
    root = fleet(web=app("web", deploy='domain = "app.example.com"'))
    assert routes(root) == {}


@pytest.mark.parametrize(
    ("access", "words"),
    [
        ('mode = "typo"', "typo"),
        ('mode = "password"', "password"),
        ("", "missing"),
        ('mode = "public"\n[access.password]\nusers = ["ops"]', "access.password"),
    ],
)
def test_access_that_v3_cannot_enforce_raises(
    fleet: Callable[..., Path], access: str, words: str
) -> None:
    root = fleet(web=app("web", access=access, deploy='domain = "app.example.com"'))
    with pytest.raises(BayError, match=words):
        compile_fleet_manifests(root, "prod")


def test_a_service_has_its_own_access_mode(fleet: Callable[..., Path]) -> None:
    services = (
        '[services.admin]\npath = "/admin"\n[services.admin.access]\nmode = "tailnet"\n'
        '[services.api]\npath = "/api"\n'
        '[services.jobs]\ndomain = "jobs.example.com"\n[services.jobs.access]\nmode = "internal"\n'
        "[services.worker]\n"
    )
    root = fleet(web=app("web", services, **ROUTED))
    assert routes(root) == {"web": "public", "web-admin": "tailnet", "web-api": "public"}


# ── P1-36: partial manifests ────────────────────────────────────────────────


def test_project_with_remove_orphans_refuses_before_any_call(fleet: Callable[..., Path]) -> None:
    root = fleet(web=app("web"))
    box = FakeBox("web", "other-app")
    assert_refused(up(root, box, project="web", remove_orphans=True), box, "--remove-orphans")
    assert box.calls == 0


def test_a_scoped_up_refuses_when_the_box_runs_other_apps(fleet: Callable[..., Path]) -> None:
    root = fleet(web=app("web"), other=app("other"))
    box = FakeBox("web", "other", "traefik")
    result = up(root, box, project="web")
    assert_refused(result, box, "other")
    assert "traefik" not in result["error"]


def test_a_scoped_up_passes_when_nothing_else_runs(fleet: Callable[..., Path]) -> None:
    root = fleet(web=app("web"))
    box = FakeBox("web", "traefik", "bay-webhook")
    assert up(root, box, project="web")["ok"] is True


def test_a_full_up_only_warns_about_unknown_containers(fleet: Callable[..., Path]) -> None:
    root = fleet(web=app("web"))
    box = FakeBox("web", "by-hand", "traefik")
    planned = plan(root, box)
    assert planned["apply_refusals"] == []
    assert ["by-hand" in text and "traefik" not in text for text in planned["warnings"]] == [True]
    # The apply does not remove it, so it is no action and no reason for an approval.
    assert planned["boxes"]["eu1"]["actions"] == [{"kind": "NoOp", "name": "web"}]
    assert planned["boxes"]["eu1"]["is_noop"] is True
    assert planned["summary"] == {"NoOp": 1}
    assert planned["policy_evaluation"]["blast_radius"] == 0
    assert up(root, box)["ok"] is True


def test_remove_orphans_still_plans_the_removals(fleet: Callable[..., Path]) -> None:
    root = fleet(web=app("web"))
    planned = plan(root, FakeBox("web", "by-hand"), remove_orphans=True)
    assert planned["summary"] == {"NoOp": 1, "Remove": 1}
    assert planned["policy_evaluation"]["requires_human_approval"] is True


# ── P1-37: approvals see routes and expire ──────────────────────────────────


def test_a_changed_access_mode_needs_approval(fleet: Callable[..., Path]) -> None:
    private = app("web", access='mode = "tailnet"', deploy='domain = "app.example.com"')
    root = fleet(web=private)
    before = live(root)
    unchanged = plan(root, FakeBox("web", live_routes=before))["policy_evaluation"]
    assert unchanged["requires_human_approval"] is False

    fleet(web=app("web", **ROUTED))
    box = FakeBox("web", live_routes=before)
    opened = plan(root, box)["policy_evaluation"]
    assert opened["requires_human_approval"] is True
    assert opened["blast_radius"] == 1
    assert "app.example.com" in " ".join(opened["reasons"])
    assert opened["approval_digest"] != unchanged["approval_digest"]
    assert up(root, box)["policy_refused"] is True
    assert box.applied == []


def test_removed_added_and_unreadable_routes_need_approval(fleet: Callable[..., Path]) -> None:
    root = fleet(web=app("web", **ROUTED))
    routed = live(root)
    changes = {
        "added": plan(root, FakeBox("web")),
        "not checked": plan(root, FakeBox("web", routes_fail=True)),
    }
    fleet(web=app("web"))
    changes["removed"] = plan(root, FakeBox("web", live_routes=routed))
    for change, planned in changes.items():
        found = planned["boxes"]["eu1"]["route_changes"]
        assert [entry["change"] for entry in found] == [change]
        assert planned["policy_evaluation"]["risk"] == "high"


def test_two_compiles_have_the_same_digest(fleet: Callable[..., Path]) -> None:
    root = fleet(web=app("web", '[env]\nMODE = "a"\n'))
    init_v3_keys(root)
    digests = {
        plan(root, FakeBox("web"))["policy_evaluation"]["approval_digest"] for _ in range(2)
    }
    assert len(digests) == 1


@pytest.mark.parametrize(
    "changed",
    [
        app("web", 'release = "./other"'),
        app("web", '[[jobs]]\nname = "tick"\nschedule = "0 2 * * *"\ncommand = "tick"\n'),
        app("web", WITH_VOLUME),
    ],
    ids=["release", "job", "volume"],
)
def test_the_digest_covers_more_than_containers_and_images(
    fleet: Callable[..., Path], changed: str
) -> None:
    root = fleet(web=app("web", 'release = "./migrate"'))
    before = plan(root, FakeBox("web"))["policy_evaluation"]["approval_digest"]
    fleet(web=changed)
    assert plan(root, FakeBox("web"))["policy_evaluation"]["approval_digest"] != before


def _aged_record(private_key: str, approved_at: str | None) -> dict[str, Any]:
    record = create_approval_record({"approval_digest": "sha256:x", "env": "prod"})
    record["approved_at"] = approved_at
    raw = base64.b64decode(private_key)
    key = v3_control.Ed25519PrivateKey.from_private_bytes(raw)
    signature = key.sign(v3_control._canonical_approval_bytes(record))
    return {**record, "signature": base64.b64encode(signature).decode()}


def test_an_approval_record_expires() -> None:
    public, private = generate_signing_keypair()
    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)

    def _verify(approved_at: str | None) -> tuple[bool, str]:
        return verify_approval(
            "sha256:x",
            approval_record=_aged_record(private, approved_at),
            signing_public_key_b64=public,
            now=now,
        )

    assert _verify((now - timedelta(hours=23)).isoformat())[0] is True
    for too_old in ((now - timedelta(hours=25)).isoformat(), None, "", "yesterday"):
        ok, reason = _verify(too_old)
        assert ok is False
        assert "older" in reason or "expired" in reason
    assert _verify((now + timedelta(hours=1)).isoformat())[0] is False


# ── P1-38: secrets ──────────────────────────────────────────────────────────

WITH_SECRET = app("web", 'secrets = ["API_KEY"]')


def _vault(root: Path, text: str, *, password: str | None) -> Path:
    path = root / "group_vars" / "prod" / "secrets.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if password is not None:
        pass_file = root / ".vault_pass"
        pass_file.write_text(password + "\n", encoding="utf-8")
        subprocess.run(
            [ansible.tool("ansible-vault"), "encrypt", "--vault-password-file", pass_file, path],
            check=True,
            capture_output=True,
        )
    return path


def _assert_no_secrets_no_apply(root: Path, *words: str) -> None:
    box = FakeBox()
    with pytest.raises(BayError) as caught:
        up(root, box)
    assert box.calls == 0
    for word in ("group_vars/prod/secrets.yml", *words):
        assert word in str(caught.value)
    assert SECRET not in str(caught.value)
    # A plan is still possible, and it says the same.
    planned = plan(root, FakeBox())
    assert planned["ok"] is True
    assert any("group_vars/prod/secrets.yml" in text for text in planned["warnings"])


def test_up_reads_the_vault_and_fails_on_a_wrong_or_missing_password(
    fleet: Callable[..., Path],
) -> None:
    root = fleet(web=WITH_SECRET)
    init_v3_keys(root)
    _vault(root, f"secrets:\n  WEB_API_KEY: {SECRET}\n", password="right")
    good = FakeBox()
    assert up(root, good)["ok"] is True
    assert [env.service for env in good.applied[0].env_files] == ["web"]

    (root / ".vault_pass").write_text("wrong\n", encoding="utf-8")
    _assert_no_secrets_no_apply(root, "not decrypted")
    (root / ".vault_pass").unlink()
    _assert_no_secrets_no_apply(root, ".vault_pass")


@pytest.mark.parametrize(
    ("text", "words"),
    [
        ("secrets:\n  OTHER: x\n", "WEB_API_KEY"),
        ("secrets:\n  WEB_API_KEY:\n", "WEB_API_KEY"),
        (f"secrets: [\n  {SECRET}\n", "not valid YAML"),
        (f"secrets: {SECRET}\n", "no `secrets:` table"),
    ],
    ids=["other-key", "no-value", "broken-yaml", "no-table"],
)
def test_up_fails_on_a_secret_without_a_value(
    fleet: Callable[..., Path], text: str, words: str
) -> None:
    root = fleet(web=WITH_SECRET)
    _vault(root, text, password=None)
    _assert_no_secrets_no_apply(root, words)


def test_up_fails_on_a_broken_local_secrets_file(fleet: Callable[..., Path]) -> None:
    root = fleet(web=app("web"))
    (root / ".bay-secrets.prod.json").write_text(f'{{"web": {SECRET}', encoding="utf-8")
    with pytest.raises(BayError, match=r"\.bay-secrets\.prod\.json"):
        up(root, FakeBox())


def test_secrets_of_other_boxes_and_environments_are_not_needed(
    fleet: Callable[..., Path],
) -> None:
    other_env = WITH_SECRET.replace("web", "stage").replace("deploy.prod", "deploy.staging")
    other_box = app("far", 'secrets = ["API_KEY"]', deploy='box = "eu2"')
    replaced = app("web", 'secrets = ["API_KEY"]', deploy="secrets = []")
    root = fleet('[boxes.eu2]\nenv = "prod"\n', web=replaced, stage=other_env, far=other_box)
    notes = CompileNotes()
    compile_fleet_manifests(root, "prod", box="eu1", strict_secrets=True, notes=notes)
    assert notes.secrets == []


def test_a_fleet_without_vault_and_secrets_passes(fleet: Callable[..., Path]) -> None:
    assert up(fleet(web=app("web")), FakeBox())["ok"] is True


# ── P1-39: published public keys ────────────────────────────────────────────


def test_keys_init_keeps_published_keys_when_the_private_keys_are_elsewhere(
    fleet: Callable[..., Path],
) -> None:
    root = fleet()
    init_v3_keys(root)
    published = (root / KEYS_PUBLIC_FILE).read_bytes()
    private = sorted(path for path in (root / ".bay-keys").rglob("*.key"))
    assert len(private) == 2
    assert init_v3_keys(root)["warnings"] == []
    for path in private:
        path.unlink()

    again = init_v3_keys(root)
    assert (root / KEYS_PUBLIC_FILE).read_bytes() == published
    assert again["changed"] is False
    assert again["signing_key_created"] is False and again["boxes_created"] == []
    assert len(again["warnings"]) == 2 and "add-signer" in again["warnings"][0]
    assert list((root / ".bay-keys").rglob("*.key")) == []

    forced = init_v3_keys(root, force=True)
    assert forced["boxes_created"] == ["eu1"]
    assert (root / KEYS_PUBLIC_FILE).read_bytes() != published


def test_keys_init_reads_the_key_files_of_migrate_prepare(fleet: Callable[..., Path]) -> None:
    root = fleet()
    sign_pub, sign_priv = generate_signing_keypair()
    box_pub, box_priv = generate_box_keypair()
    files = {
        "signing.ed25519.key": {"key_id": "fleet-x", "private_key_b64": sign_priv},
        "boxes/eu1.x25519.key": {"box": "eu1", "private_key_b64": box_priv},
    }
    for rel, doc in files.items():
        path = root / ".bay-keys" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc), encoding="utf-8")

    # Nothing is published yet: the keys on this machine are, and no new ones.
    first = init_v3_keys(root)
    assert first["warnings"] == [] and first["boxes_created"] == []
    doc = json.loads((root / KEYS_PUBLIC_FILE).read_text(encoding="utf-8"))
    assert (doc["signing_public_key_b64"], doc["signing_key_id"]) == (sign_pub, "fleet-x")
    assert doc["boxes"]["eu1"]["public_key_b64"] == box_pub
    assert resolve_published_key(root, box_pub, box="eu1") == (box_pub, "", "")

    other_pub, _ = generate_box_keypair()
    key, _, warning = resolve_published_key(root, other_pub, box="eu1")
    assert key == other_pub and "another private key" in warning


def test_keys_init_does_not_write_over_a_private_key_it_cannot_read(
    fleet: Callable[..., Path],
) -> None:
    root = fleet()
    path = root / ".bay-keys" / "signing.key"
    path.parent.mkdir()
    path.write_text("not a key\n", encoding="utf-8")
    with pytest.raises(BayError, match="not replaced"):
        init_v3_keys(root)
    assert path.read_text(encoding="utf-8") == "not a key\n"


# ── P1-40: plaintext env ────────────────────────────────────────────────────


def test_up_refuses_to_send_secrets_to_a_box_without_a_key(fleet: Callable[..., Path]) -> None:
    root = fleet(web=WITH_SECRET)
    secrets = {"web": {"API_KEY": SECRET}}
    box = FakeBox()
    result = up(root, box, secrets=secrets)
    assert_refused(result, box, "eu1", "bay v3 keys init --box eu1")
    assert box.calls == 0  # the plan request would hold the value already
    assert SECRET not in json.dumps(result)
    assert plan(root, FakeBox(), secrets=secrets)["ok"] is True

    init_v3_keys(root)
    assert up(root, box, secrets=secrets)["ok"] is True


def test_an_ssh_box_and_an_app_without_env_need_no_key(fleet: Callable[..., Path]) -> None:
    ssh = fleet(box='transport = "ssh"', web=WITH_SECRET)
    assert up(ssh, FakeBox(), secrets={"web": {"API_KEY": SECRET}})["ok"] is True
    assert up(fleet(web=app("web")), FakeBox())["ok"] is True


# ── P1-41: one compile ──────────────────────────────────────────────────────


def test_up_applies_the_manifest_that_it_planned(
    fleet: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = fleet(web=app("web"))
    compiles: list[dict[str, HostManifest]] = []
    original = compile_fleet_manifests

    def _counted(*args: Any, **kwargs: Any) -> dict[str, HostManifest]:
        compiles.append(original(*args, **kwargs))
        return compiles[-1]

    monkeypatch.setattr(v3_control, "compile_fleet_manifests", _counted)
    box = FakeBox()
    assert up(root, box)["ok"] is True
    assert len(compiles) == 1
    assert box.applied == box.planned == [compiles[0]["eu1"]]


# ── P1-42: rotate a named secret ────────────────────────────────────────────


def tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_rotate_without_a_value_changes_nothing(fleet: Callable[..., Path]) -> None:
    root = fleet()
    before = tree(root)
    result = rotate_box_secret(root, "eu1", secret_name="API_KEY")
    assert result["ok"] is False and "nothing changed" in result["error"]

    shown = CliRunner().invoke(
        v3_cmd.v3_app, ["keys", "rotate", "eu1", "--secret-name", "API_KEY", "--fleet", str(root)]
    )
    assert shown.exit_code == 1
    assert "bay vault edit" in shown.output and "Rotated" not in shown.output
    assert tree(root) == before
    assert not (root / ".bay-keys").exists()


# ── P1-43: parts that are not in the manifest ───────────────────────────────


def test_up_refuses_an_app_that_has_only_a_lock(fleet: Callable[..., Path]) -> None:
    root = fleet(web=app("web"))
    write_lock(root, "web", prod="eu1")
    assert up(root, FakeBox("web"))["ok"] is True

    write_lock(root, "elsewhere", prod="eu9")
    write_lock(root, "never-deployed")
    assert up(root, FakeBox("web"))["ok"] is True

    write_lock(root, "shop", prod=None)  # no box in the lock means default_box
    (root / "projects" / "flat.lock").write_text(
        json.dumps({"lock_version": 1, "name": "flat", "envs": {"prod": {"box": "eu1"}}}),
        encoding="utf-8",
    )
    box = FakeBox("web")
    assert_refused(up(root, box), box, "shop", "flat")
    assert not any("elsewhere" in text for text in plan(root, box)["warnings"])
    # A scoped run asks only for its own project.
    assert up(root, FakeBox("web"), project="web")["ok"] is True


def test_up_refuses_a_second_environment_on_the_box(fleet: Callable[..., Path]) -> None:
    root = fleet(web=app("web"))
    write_lock(root, "web", prod="eu1", staging="eu1")
    box = FakeBox("web")
    assert_refused(up(root, box), box, "staging")


def test_up_refuses_resource_secrets_and_needs(fleet: Callable[..., Path]) -> None:
    resource = (
        '[resources.postgres]\nkind = "postgres"\nimage = "postgres:16"\nbox = "eu1"\n'
        '[resources.postgres.secrets]\nPOSTGRES_PASSWORD = "PG"\n'
    )
    root = fleet(resource, web=app("web", 'needs = ["postgres"]'))
    box = FakeBox("web", "postgres")
    assert_refused(up(root, box), box, "resource postgres", "web: v3 does not connect `needs`")


def test_up_refuses_an_unknown_project(fleet: Callable[..., Path]) -> None:
    root = fleet(web=app("web"))
    box = FakeBox()
    assert_refused(up(root, box, project="wbe"), box, "wbe")


# ── P1-44: settings that v3 drops ───────────────────────────────────────────


def _schema_keys() -> dict[str, set[str]]:
    toml = json.loads((SCHEMAS / "bay_toml.schema.json").read_text(encoding="utf-8"))
    defs = toml["$defs"]
    deploy = defs["deploy_env"]["properties"]
    fleet_doc = json.loads((SCHEMAS / "bay_fleet.schema.json").read_text(encoding="utf-8"))
    resource = fleet_doc["$defs"]["resource"]["properties"]
    return {
        "app": set(toml["properties"]),
        "deploy": set(deploy),
        "deploy.service": set(deploy["services"]["additionalProperties"]["properties"]),
        "deploy.build": set(deploy["build"]["properties"]),
        "service": set(defs["service"]["properties"]),
        "access": set(defs["access"]["properties"]),
        "build": set(defs["build"]["properties"]),
        "mount": set(defs["mount"]["properties"]),
        "job": set(defs["job"]["properties"]),
        "resource": set(resource),
        "resource.backup": set(resource["backup"]["properties"]),
    }


def test_every_schema_key_is_in_one_list() -> None:
    schema = _schema_keys()
    assert schema.keys() == v3_control._V3_KEYS.keys()
    for level, keys in schema.items():
        known = v3_control._V3_KEYS[level]
        groups = [known.compiled, known.no_effect, known.unsupported]
        listed = [key for group in groups for key in group]
        assert len(listed) == len(set(listed)), f"{level}: a key is in two lists"
        assert keys <= set(listed), f"{level}: decide what v3 does with {keys - set(listed)}"


@pytest.mark.parametrize(
    ("body", "deploy", "words"),
    [
        ('dns = ["192.0.2.53"]', "", "dns"),
        ("[log_rotation]\nmax_file = 3\n", "", "log_rotation"),
        ('[[mounts]]\nfrom = "app.conf"\npath = "/app.conf"\n', "", "mounts.from"),
        (WITH_VOLUME + 'owner = "472"\n', "", "mounts.owner"),
        ("", 'aliases = ["www.example.com"]', "deploy.prod.aliases"),
        ('cpus = "1.5"', "", "cpus"),
        ('[services.worker]\negress = "public"\n', "", "services.worker.egress"),
        ('[env]\nA = "b"\n[services.worker]\ncommand = "run"\n', "", "services.worker.inherit"),
        ("made_up_key = 1", "", "made_up_key"),
    ],
)
def test_up_refuses_a_setting_that_v3_drops(
    fleet: Callable[..., Path], body: str, deploy: str, words: str
) -> None:
    root = fleet(web=app("web", body, deploy=deploy))
    init_v3_keys(root)
    box = FakeBox("web", "web-worker")
    assert_refused(up(root, box), box, f"web: v3 does not apply {words}")
    planned = plan(root, box)
    assert planned["ok"] is True
    assert any(words in text for text in planned["warnings"])


@pytest.mark.parametrize("key", ["open", "locked"])
def test_up_refuses_access_rules_for_single_paths(fleet: Callable[..., Path], key: str) -> None:
    access = f'mode = "public"\n{key} = ["/admin"]'
    root = fleet(web=app("web", access=access, deploy='domain = "app.example.com"'))
    box = FakeBox("web")
    assert_refused(up(root, box), box, f"web: v3 does not apply access.{key}")
    assert plan(root, box)["ok"] is True


def test_up_refuses_a_resource_setting_that_v3_drops(fleet: Callable[..., Path]) -> None:
    resource = '[resources.cache]\nkind = "redis"\nimage = "redis:7"\nexpose = "loopback"\n'
    root = fleet(resource, web=app("web"))
    box = FakeBox("web", "cache")
    assert_refused(up(root, box), box, "resource cache: v3 does not apply expose")


def test_settings_without_effect_pass(fleet: Callable[..., Path]) -> None:
    root = fleet(web='publish = true\nfleet = "demo-fleet"\n' + app("web"))
    assert plan(root, FakeBox("web"))["warnings"] == []


# ── P1-45: add-signer ───────────────────────────────────────────────────────


def test_add_signer_generate_never_replaces_a_key(fleet: Callable[..., Path]) -> None:
    root = fleet()
    key = Path(add_signer_key(root, "alice", generate=True)["private_key_path"])
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    before = tree(root)
    with pytest.raises(BayError, match="keys rotate"):
        add_signer_key(root, "alice", generate=True)
    assert tree(root) == before

    # Only the file, or only the published entry, is enough to refuse.
    (root / KEYS_PUBLIC_FILE).unlink()
    with pytest.raises(BayError, match="already exists"):
        add_signer_key(root, "alice", generate=True)
    assert key.read_bytes() == before[str(key.relative_to(root))]
    add_signer_key(root, "bob", public_key_b64=generate_signing_keypair()[0])
    with pytest.raises(BayError, match="already exists"):
        add_signer_key(root, "bob", generate=True)
    assert not key.with_name("bob.ed25519.key").exists()


def test_add_signer_removes_only_its_own_file_when_it_cannot_publish(
    fleet: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = fleet()
    alice = Path(add_signer_key(root, "alice", generate=True)["private_key_path"])
    write = v3_control._atomic_write_text

    def _fails(path: Path, text: str, **kwargs: Any) -> None:
        if path.name == KEYS_PUBLIC_FILE:
            raise OSError("disk full")
        write(path, text, **kwargs)

    monkeypatch.setattr(v3_control, "_atomic_write_text", _fails)
    with pytest.raises(OSError, match="disk full"):
        add_signer_key(root, "bob", generate=True)
    assert [path.name for path in alice.parent.iterdir()] == [alice.name]


# ── P1-25, P1-31, P1-32: seams ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "repo",
    [
        "https://github.com/example-org/web.git",
        "https://github.com/example-org/web/",
        "git@github.com:example-org/web.git",
        "ssh://git@github.com:22/example-org/web.git",
        "github.com:example-org/web",
        "example-org/web",
    ],
)
def test_build_target_names_the_repository_as_github_does(
    fleet: Callable[..., Path], repo: str
) -> None:
    build = 'name = "web"\nport = 80\n[access]\nmode = "internal"\n[deploy.prod]\n[build]\n'
    root = fleet(web=f'{build}repo = "{repo}"\n')
    assert compile_fleet_manifests(root, "prod")["eu1"].build_targets[0].repo == "example-org/web"

    fleet(web=build)
    lock = {"lock_version": 2, "name": "web", "repo": repo, "envs": {}}
    (root / "projects" / "web" / "bay.lock").write_text(json.dumps(lock), encoding="utf-8")
    assert compile_fleet_manifests(root, "prod")["eu1"].build_targets[0].repo == "example-org/web"


def test_acl_routes_match_the_whole_host_name(fleet: Callable[..., Path]) -> None:
    routes_toml = (
        '[boxes.eu10]\nenv = "prod"\ntailnet_ip = "192.0.2.12"\n'
        '[boxes.gate]\nenv = "prod"\ntailnet_ip = "192.0.2.13"\n'
        '[tailnet]\ningress_box = "gate"\n'
        '[tailnet.routes.web]\ndomain = "app.example.com"\nupstream = "http://{}:8080"\n'
    )
    for host in ("eu10", "eu10.tailnet.internal"):
        compiled = compile_fleet_acl(fleet(routes_toml.format(host)))
        assert compiled["expected_peers"] == [["gate", "eu10"]]


def test_a_named_signer_never_falls_back_to_the_fleet_key(fleet: Callable[..., Path]) -> None:
    root = fleet(web=app("web"))
    fleet_key_id = init_v3_keys(root)["signing_key_id"]
    with pytest.raises(BayError, match="alice"):
        compile_fleet_manifests(root, "prod", signer_key_id="alice")
    add_signer_key(root, "alice", generate=True)
    for name in ("alice", fleet_key_id):
        manifest = compile_fleet_manifests(root, "prod", signer_key_id=name)["eu1"]
        assert manifest.signer_key_id == name


# ── P1-78: forensics ────────────────────────────────────────────────────────


def test_a_bundle_is_found_behind_a_box_that_does_not_answer(fleet: Callable[..., Path]) -> None:
    class _Box:
        def __init__(self, found: bool) -> None:
            self.found = found

        def get_forensic(self, bundle_id: str) -> dict[str, Any]:
            if not self.found:
                raise BaydClientError("connection refused")
            return {"ok": True, "forensic": {"bundle_id": bundle_id}}

    root = fleet('[boxes.eu2]\nenv = "prod"\n')
    clients = {"eu1": _Box(False), "eu2": _Box(True)}
    assert direct_forensics(root, "prod", bundle_id="fb-1", box_clients=clients)["box"] == "eu2"
    clients["eu2"] = _Box(False)
    missing = direct_forensics(root, "prod", bundle_id="fb-1", box_clients=clients)
    assert missing["ok"] is False and set(missing["errors"]) == {"eu1", "eu2"}


# ── The guards against a real bayd ──────────────────────────────────────────


def test_the_guards_read_a_real_bayd(fleet: Callable[..., Path], tmp_path: Path) -> None:
    root = fleet(web=app("web", **ROUTED), other=app("other"))
    with running_bayd(tmp_path, box_name="eu1") as (url, docker, _server):
        client = BaydClient(url, box_name="eu1", bearer_token="test-bearer-token")
        clients = {"eu1": client}
        refused = direct_up(root, "prod", box_clients=clients)
        assert refused["refused"] is True and docker.containers == {}

        # The box as `bay migrate` leaves it: everything runs, and the routes are known.
        client.apply(compile_fleet_manifests(root, "prod")["eu1"])
        same = direct_plan(root, "prod", box_clients=clients)
        assert same["policy_evaluation"]["blast_radius"] == 0 and same["warnings"] == []
        assert direct_up(root, "prod", box_clients=clients)["ok"] is True

        scoped = direct_up(root, "prod", project="web", box_clients=clients)
        assert scoped["refused"] is True and "other" in scoped["error"]

        fleet(web=app("web", access='mode = "tailnet"', deploy='domain = "app.example.com"'))
        changed = direct_plan(root, "prod", box_clients=clients)
        assert changed["policy_evaluation"]["requires_human_approval"] is True
        [entry] = changed["boxes"]["eu1"]["route_changes"]
        assert entry["change"].startswith("changed (")


# ── CLI: bay v3 (P1-51, P1-83) ──────────────────────────────────────────────


def run(command: typer.Typer, *args: str) -> Any:
    return CliRunner().invoke(command, list(args))


def _use(monkeypatch: pytest.MonkeyPatch, client: Any) -> None:
    monkeypatch.setattr(v3_control, "default_box_client", lambda _name, _cfg: client)


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_cli_prints_why_an_apply_or_plan_stops(
    fleet: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = fleet(web=app("web"), other=app("other"))
    box = FakeBox("web", "other")
    _use(monkeypatch, box)
    args = ("prod", "--project", "web", "--fleet", str(root))
    refused = run(v3_cmd.v3_app, "up", *args)
    assert refused.exit_code == 1
    assert "nothing was changed" in _flat(refused.output) and "other" in refused.output
    assert json.loads(run(v3_cmd.v3_app, "up", *args, "--json").stdout)["refused"] is True

    planned = run(v3_cmd.v3_app, "plan", *args)
    assert planned.exit_code == 0
    assert "refuses this plan" in _flat(planned.output) and "Next:" not in planned.output
    assert box.applied == []

    class _Down:
        def plan(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise BaydClientError("connection refused")

    _use(monkeypatch, _Down())
    failed = run(v3_cmd.v3_app, "up", "prod", "--fleet", str(root))
    assert failed.exit_code == 1
    assert "pre-apply plan failed" in _flat(failed.output)
    assert "connection refused" in _flat(failed.output)


@pytest.mark.parametrize("command", ["status", "top"])
def test_cli_says_when_a_status_came_over_ssh(
    fleet: Callable[..., Path], monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    answer = {"ok": True, "containers": {}, "bayd_reachable": False, "bayd_error": "refused"}

    class _Box:
        def status(self, **_kwargs: Any) -> dict[str, Any]:
            return dict(answer)

    _use(monkeypatch, _Box())
    root = fleet()
    down = run(v3_cmd.v3_app, command, "prod", "--fleet", str(root))
    assert down.exit_code == 0
    assert "bayd does not answer" in _flat(down.output)
    answer["bayd_reachable"] = True
    assert "does not answer" not in run(
        v3_cmd.v3_app, command, "prod", "--fleet", str(root)
    ).output


# ── CLI: bay preview (P1-46, P1-36, P1-85) ──────────────────────────────────

PREVIEW_BOX = '[boxes.pre1]\nenv = "preview"\n'
UP = ("up", "7", "--project", "web", "--image", "example/web:7", "--domain", "example.com")
DOWN = ("down", "7", "--project", "web")


def test_preview_down_apply_is_refused_without_a_call(
    fleet: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = fleet(PREVIEW_BOX, web=app("web"))
    box = FakeBox("web", "web-pr-7")
    _use(monkeypatch, box)
    for extra in ((), ("--box", "eu1")):
        refused = run(v3_cmd.preview_app, *DOWN, "--fleet", str(root), *extra, "--apply")
        assert refused.exit_code == 1
        assert "web-pr-7" in refused.output and "not available yet" in _flat(refused.output)
    as_json = run(v3_cmd.preview_app, *DOWN, "--fleet", str(root), "--apply", "--json")
    assert as_json.exit_code == 1
    assert json.loads(as_json.stdout)["targets"]["container"] == "web-pr-7"
    assert box.calls == 0
    assert run(v3_cmd.preview_app, *DOWN, "--fleet", str(root)).exit_code == 0


@pytest.mark.parametrize("command", [UP, DOWN], ids=["up", "down"])
@pytest.mark.parametrize("extra", [(), ("--apply",)], ids=["dry", "apply"])
def test_preview_never_falls_back_to_the_default_box(
    fleet: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    command: tuple[str, ...],
    extra: tuple[str, ...],
) -> None:
    root = fleet(web=app("web"))
    box = FakeBox("web")
    _use(monkeypatch, box)
    result = run(v3_cmd.preview_app, *command, "--fleet", str(root), *extra)
    assert result.exit_code == 1
    assert isinstance(result.exception, BayError) and result.exception.exit_code == 1
    assert box.calls == 0
    with pytest.raises(BayError, match="preview"):
        build_preview_manifest(root, "web", 7, "example/web:7", "example.com")
    with pytest.raises(BayError, match="preview"):
        teardown_preview_manifest(root, "web", 7)


@pytest.mark.parametrize("name", ["eu1", "unknown"])
def test_preview_up_apply_refuses_a_box_of_another_environment(
    fleet: Callable[..., Path], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    root = fleet(PREVIEW_BOX, web=app("web"))
    box = FakeBox()
    _use(monkeypatch, box)
    # --env names the environment of the manifest, it does not make the box a preview box.
    args = (*UP, "--fleet", str(root), "--box", name, "--env", "preview", "--apply")
    refused = run(v3_cmd.preview_app, *args)
    assert refused.exit_code == 1
    assert name in refused.output
    assert box.calls == 0


def test_preview_up_apply_keeps_other_containers_of_the_box(
    fleet: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = fleet(PREVIEW_BOX, web=app("web"))
    busy = FakeBox("web-pr-6", "traefik")
    _use(monkeypatch, busy)
    refused = run(v3_cmd.preview_app, *UP, "--fleet", str(root), "--apply")
    assert refused.exit_code == 1
    assert "web-pr-6" in refused.output and "traefik" not in refused.output
    assert busy.applied == []

    free = FakeBox("web-pr-7", "traefik")
    _use(monkeypatch, free)
    assert run(v3_cmd.preview_app, *UP, "--fleet", str(root), "--apply").exit_code == 0
    assert [spec.name for spec in free.applied[0].containers] == ["web-pr-7"]


@pytest.mark.parametrize("domain", ["example.com`) || Host(`x", "exam ple", "a..b", "-a.com"])
def test_preview_domain_must_be_a_domain(domain: str) -> None:
    with pytest.raises(BayError, match="not a domain"):
        preview_domain(7, domain)


# ── P1-84: bay dev ──────────────────────────────────────────────────────────


def test_dev_compose_keeps_text_as_text() -> None:
    values = ["1.10", "1e3", "0x1F", "12:30", ".5", "+1", "2026-01-01", "a:", "on", "v1.2", "x/y"]
    text = dump_compose_yaml({"environment": {f"K{i}": v for i, v in enumerate(values)}})
    assert list(yaml.safe_load(text)["environment"].values()) == values
    # docker compose turns $$ into one $ and leaves the rest alone.
    assert yaml.safe_load(dump_compose_yaml({"A": "pa$$w$HOME"}))["A"] == "pa$$$$w$$HOME"
