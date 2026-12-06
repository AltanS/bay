"""M115/S06: the deploy receipt, `bay status --json`, and the missing-secret check.

The receipt is written by `bay_reconcile.receipt` on the box and read back by
`bay_cli.receipts` through an Ansible ad-hoc `cat`. The tests run both halves
against a temp directory, with a fake runner standing in for SSH: it answers
the `cat` the way the `ansible.posix.json` callback does.
"""

from __future__ import annotations

import io
import json
import shlex
import subprocess
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import yaml
from typer.testing import CliRunner

from bay_cli import receipts, secrets_check
from bay_cli.cli import app
from bay_cli.context import Context
from bay_reconcile import receipt as box_receipt
from bay_reconcile.__main__ import reconcile
from bay_reconcile.bundle import load_bundle
from bay_reconcile.models import ContainerState

_REPO = Path(__file__).resolve().parent.parent
_SCHEMA = json.loads((_REPO / "src/bay_cli/schemas/status.schema.json").read_text())
_RECEIPT_SCHEMA = {"$defs": _SCHEMA["$defs"], "$ref": "#/$defs/receipt"}
_RECONCILE_TASKS = _REPO / "roles/container_lifecycle/tasks/reconcile.yml"


# ── helpers ──────────────────────────────────────────────────────────────


def _fleet(tmp_path: Path, envs: tuple[str, ...] = ("production",)) -> Context:
    root = tmp_path / "fleet"
    (root / "hosts").mkdir(parents=True)
    for env in envs:
        (root / "hosts" / env).write_text(f"[{env}]\napp-1\n")
    (root / "group_vars" / "all").mkdir(parents=True)
    return Context.for_fleet_root(root, _REPO)


_BUNDLE = {
    "stack": "bay",
    "containers": [
        {
            "name": "web",
            "image": "acme/web:1",
            "type": "service",
            "config_hash": "h-web",
            "env": {"SESSION_SECRET": "must-never-reach-a-receipt"},
        },
        {"name": "postgres", "image": "postgres:16", "type": "accessory", "config_hash": "h-pg"},
    ],
}

_REPORT = {
    "plan": {"Recreate": 1, "NoOp": 1, "Remove": 1},
    "ok": True,
    "changed": True,
    "results": [
        {"kind": "NoOp", "name": "postgres", "status": "skipped", "detail": ""},
        {"kind": "CanarySwap", "name": "web", "status": "done", "detail": ""},
        {"kind": "Remove", "name": "old-worker", "status": "done", "detail": ""},
    ],
    "state": {
        "web": {"status": "running", "health": "healthy"},
        "postgres": {"status": "running", "health": None},
    },
}

_META = {
    "env": "production",
    "box": "app-1",
    "framework_version": "2.0.0",
    "framework_commit": "f" * 40,
    "fleet_commit": "a" * 40,
    "fleet_dirty": False,
    "reconcile_rc": 0,
}


def _fake_ssh(box_dir: Path, *, boxes: dict[str, str] | None = None, calls: list | None = None):
    """A runner that answers `ansible <env> -m command -a "cat <path>"` from ``box_dir``.

    ``boxes`` maps box name -> "local" (read ``box_dir``) or "unreachable".
    """
    boxes = boxes or {"app-1": "local"}

    def run(
        argv: list[str], extra_env: dict[str, str], cwd: Path
    ) -> subprocess.CompletedProcess[str]:
        if calls is not None:
            calls.append((argv, extra_env, cwd))
        cmd = shlex.split(argv[argv.index("-a") + 1])
        assert cmd[0] == "cat" and len(cmd) == 2, "exactly one cat per box"
        remote = Path(cmd[1])
        local = box_dir / remote.relative_to(box_receipt.RECEIPTS_DIR)
        hosts: dict[str, Any] = {}
        for name, mode in boxes.items():
            if mode == "unreachable":
                hosts[name] = {"unreachable": True, "msg": "ssh: connect to host timed out"}
            elif local.is_file():
                hosts[name] = {"rc": 0, "stdout": local.read_text().rstrip("\n"), "stderr": ""}
            else:
                hosts[name] = {
                    "rc": 1,
                    "failed": True,
                    "stdout": "",
                    "stderr": f"cat: {remote}: No such file or directory",
                }
        doc = {
            "plays": [
                {
                    "play": {"name": "Ansible Ad-Hoc"},
                    "tasks": [{"task": {"name": "ansible.builtin.command"}, "hosts": hosts}],
                }
            ],
            "stats": {},
        }
        return subprocess.CompletedProcess(argv, 2, stdout=json.dumps(doc, indent=4), stderr="")

    return run


# ── receipt ──────────────────────────────────────────────────────────────


def test_deploy_receipt_roundtrip(tmp_path: Path) -> None:
    box_dir = tmp_path / "box"
    written = box_receipt.build_receipt(meta=_META, bundle=_BUNDLE, report=_REPORT)
    box_receipt.write_receipt(written, box_receipt.receipt_path("production", box_dir))

    jsonschema.validate(written, _RECEIPT_SCHEMA)
    assert written["result"] == "ok"
    by_name = {c["name"]: c for c in written["containers"]}
    assert by_name["web"] == {
        "name": "web",
        "image": "acme/web:1",
        "image_ref": "acme/web:1",
        "commit": None,
        "commit_source": None,
        "commit_tags": None,
        "config_hash": "h-web",
        "action": "recreate",
        "failed": False,
        "healthy": True,
    }
    assert by_name["postgres"]["action"] == "noop" and by_name["postgres"]["healthy"] is None
    assert by_name["old-worker"]["action"] == "remove" and by_name["old-worker"]["image"] is None
    assert written["projects"] == {}
    assert "must-never-reach-a-receipt" not in json.dumps(written)

    cx = _fleet(tmp_path)
    calls: list = []
    doc = receipts.status_document(cx, env="production", run=_fake_ssh(box_dir, calls=calls))

    assert doc["boxes"] == [
        {"env": "production", "box": "app-1", "receipt": written, "error": None}
    ]
    assert len(calls) == 1
    argv, extra_env, cwd = calls[0]
    assert argv[argv.index("ansible") + 1] == "production"
    assert "--become" not in argv
    assert any("BatchMode=yes" in a for a in argv)
    assert extra_env["ANSIBLE_STDOUT_CALLBACK"] == "ansible.posix.json"
    assert cwd == cx.fleet_root


def test_receipt_write_is_atomic_and_keeps_the_previous_one(tmp_path: Path) -> None:
    path = box_receipt.receipt_path("production", tmp_path)
    first = box_receipt.build_receipt(
        meta=_META, bundle=_BUNDLE, report=_REPORT, deployed_at="2026-10-06T10:00:00Z"
    )
    second = box_receipt.build_receipt(
        meta={**_META, "reconcile_rc": 1},
        bundle=_BUNDLE,
        report={**_REPORT, "ok": False},
        deployed_at="2026-10-06T11:00:00Z",
    )
    box_receipt.write_receipt(first, path)
    box_receipt.write_receipt(second, path)

    assert json.loads(path.read_text())["result"] == "failed"
    assert json.loads(box_receipt.previous_path(path).read_text()) == first
    assert oct(path.stat().st_mode & 0o777) == "0o644"
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        ".production.lock",
        "production.json",
        "production.prev.json",
    ]


def test_receipt_after_a_crash_is_failed_with_unknown_actions() -> None:
    receipt = box_receipt.build_receipt(
        meta={**_META, "reconcile_rc": 1}, bundle=_BUNDLE, report=None
    )
    jsonschema.validate(receipt, _RECEIPT_SCHEMA)
    assert receipt["result"] == "failed"
    assert {c["action"] for c in receipt["containers"]} == {None}
    assert {c["failed"] for c in receipt["containers"]} == {False}


def test_receipt_marks_the_failed_action() -> None:
    """M118/01: a result with status failed sets the container's `failed` (exit 40 reads it)."""
    report = {
        **_REPORT,
        "ok": False,
        "results": [
            {"kind": "NoOp", "name": "postgres", "status": "skipped", "detail": ""},
            {"kind": "Create", "name": "web", "status": "failed", "detail": "No such image"},
        ],
    }
    receipt = box_receipt.build_receipt(
        meta={**_META, "reconcile_rc": 1}, bundle=_BUNDLE, report=report
    )
    jsonschema.validate(receipt, _RECEIPT_SCHEMA)
    by_name = {c["name"]: c for c in receipt["containers"]}
    assert (by_name["web"]["action"], by_name["web"]["failed"]) == ("create", True)
    assert by_name["postgres"]["failed"] is False


def test_status_schema_fleet_source_values() -> None:
    """M118/01 gap 26: fleet.source lists exactly the sources Context.resolve sets."""
    import inspect
    import re

    from bay_cli import context

    # Step 5 lives in _from_nearby_folders, which resolve calls.
    text = inspect.getsource(context.Context.resolve) + inspect.getsource(
        context.Context._from_nearby_folders
    )
    used = set(re.findall(r"\bSOURCE_[A-Z_]+\b", text))
    assert used, "Context.resolve names no SOURCE_* constant"
    expected = {getattr(context, name) for name in used}
    enum = _SCHEMA["properties"]["fleet"]["properties"]["source"]["enum"]
    assert sorted(enum) == sorted(expected) and len(enum) == len(expected)
    description = _SCHEMA["properties"]["fleet"]["properties"]["source"]["description"]
    assert "working directory" not in description


def test_receipt_rejects_an_env_that_would_leave_the_directory(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        box_receipt.receipt_path("../etc/passwd", tmp_path)


def test_receipt_main_reads_the_report_from_stdin(tmp_path: Path, monkeypatch) -> None:
    bundle = tmp_path / "bundle.json"
    bundle.write_text(json.dumps(_BUNDLE))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_REPORT)))
    assert (
        box_receipt.main(
            ["--meta", json.dumps(_META), "--bundle", str(bundle), "--dir", str(tmp_path / "r")]
        )
        == 0
    )
    stored = json.loads((tmp_path / "r" / "production.json").read_text())
    assert stored["fleet_commit"] == "a" * 40 and stored["result"] == "ok"


_ROUTE_FILE = """\
---
http:
  routers:
    notes-tailnet:
      rule: "Host(`notes.ts.example.com`) || Host(`memo.ts.example.com`)"
      entryPoints:
        - websecure_tailnet
      service: notes-tailnet
      middlewares:
        - tailnet-identity@file
  services:
    notes-tailnet:
      loadBalancer:
        passHostHeader: false
        servers:
          - url: "http://laptop.acme.tailnet.internal:8080"
"""


def test_receipt_records_routes(tmp_path: Path, monkeypatch) -> None:
    """M118/05: the receipt lists the routes of the rendered route file."""
    from bay_reconcile import routes as box_routes

    stack = tmp_path / "stack"
    (stack / "dynamic").mkdir(parents=True)
    (stack / box_routes.ROUTE_FILE).write_text(_ROUTE_FILE)
    want = box_routes.rendered_routes(stack)
    assert [r["name"] for r in want] == ["notes"]
    assert want[0]["domains"] == ["notes.ts.example.com", "memo.ts.example.com"]

    meta = {**_META, "stack_dir": str(stack)}
    written = box_receipt.build_receipt(meta=meta, bundle=_BUNDLE, report=_REPORT)
    assert written["routes"] == want
    jsonschema.validate(written, _RECEIPT_SCHEMA)
    # A box with no route file lists no routes; a meta with no stack_dir
    # (an older role) writes no routes key at all.
    bare = {**_META, "stack_dir": str(tmp_path / "other")}
    assert box_receipt.build_receipt(meta=bare, bundle=_BUNDLE, report=_REPORT)["routes"] == []
    assert "routes" not in box_receipt.build_receipt(meta=_META, bundle=_BUNDLE, report=_REPORT)

    # A webhook stamp keeps the routes.
    stamped = box_receipt.stamp_receipt(written, name="web", commit="ab" * 20, image="x:1")
    assert stamped is not None and stamped["routes"] == want

    # main() writes them too, from the meta the role passes.
    bundle = tmp_path / "bundle.json"
    bundle.write_text(json.dumps(_BUNDLE))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_REPORT)))
    out = tmp_path / "r"
    argv = ["--meta", json.dumps(meta), "--bundle", str(bundle), "--dir", str(out)]
    assert box_receipt.main(argv) == 0
    assert json.loads((out / "production.json").read_text())["routes"] == want

    # The role passes stack_dir in the meta.
    write = _task("Write the deploy receipt")["block"][1]["ansible.builtin.command"]["argv"]
    meta_expr = write[write.index("--meta") + 1]
    assert "'stack_dir': stack_dir" in meta_expr


def test_status_human_prints_the_route_count(tmp_path: Path, monkeypatch) -> None:
    """M118/05: bay status --env prints one line per box, with the route count."""
    from bay_cli.commands.framework import receipt_line

    cx = _fleet(tmp_path)
    box_dir = tmp_path / "box"
    receipt = box_receipt.build_receipt(meta=_META, bundle=_BUNDLE, report=_REPORT)
    receipt["routes"] = [{"name": "a"}, {"name": "b"}]
    box_receipt.write_receipt(receipt, box_receipt.receipt_path("production", box_dir))
    calls: list = []
    monkeypatch.setattr(receipts, "_default_runner", _fake_ssh(box_dir, calls=calls))

    plain = CliRunner().invoke(app, ["--fleet", str(cx.fleet_root), "status"])
    assert plain.exit_code == 0, plain.output
    assert calls == [], "plain bay status reads no box"
    one = CliRunner().invoke(app, ["--fleet", str(cx.fleet_root), "status", "--env", "production"])
    assert one.exit_code == 0, one.output
    assert len(calls) == 1
    assert "app-1: ok," in one.output and "3 containers, 2 routes" in one.output
    off = CliRunner().invoke(
        app, ["--fleet", str(cx.fleet_root), "status", "--env", "production", "--no-remote"]
    )
    assert off.exit_code == 0 and len(calls) == 1

    # No routes key, or an empty list: no route count.
    del receipt["routes"]
    line = receipt_line({"box": "app-1", "receipt": receipt, "error": None})
    assert "route" not in line
    receipt["routes"] = []
    assert "route" not in receipt_line({"box": "app-1", "receipt": receipt, "error": None})
    assert receipt_line({"box": "app-2", "receipt": None, "error": "unreachable: x"}) == (
        "app-2: unreachable: x"
    )


def test_reconciler_report_carries_post_pass_state() -> None:
    class Fake:
        def __init__(self) -> None:
            self.state = {
                "web": ContainerState(
                    "web",
                    exists=True,
                    config_hash="h-web",
                    managed=True,
                    status="running",
                    health="healthy",
                )
            }

        def observe(self, managed_label):
            return dict(self.state)

    bundle = load_bundle(
        {
            "containers": [
                {"name": "web", "image": "acme/web:1", "type": "service", "config_hash": "h-web"}
            ]
        }
    )
    code, out = reconcile(bundle, Fake())
    assert code == 0
    assert out["state"] == {
        "web": {
            "status": "running",
            "health": "healthy",
            "commit": None,
            "commit_source": None,
            "commit_tags": None,
            "image": "acme/web:1",
        }
    }


def test_receipt_records_commit_and_image_per_container(tmp_path: Path) -> None:
    """M117/05: each container's commit (label) and the image it runs, by commit tag."""
    commit = "0123456789ab" * 3 + "cdef"  # a full 40-character sha

    class Fake:
        def __init__(self) -> None:
            self.state = {
                "web": ContainerState(
                    "web",
                    exists=True,
                    image="acme/web:latest",
                    config_hash="h-web",
                    managed=True,
                    status="running",
                    health="healthy",
                    image_id="sha256:built",
                    local_image_id="sha256:built",
                    labels={"com.bay.commit": commit[:12]},
                ),
                # Built before the label existed: only the OCI revision label.
                "api": ContainerState(
                    "api",
                    exists=True,
                    image="acme/api:latest",
                    config_hash="h-api",
                    managed=True,
                    status="running",
                    image_id="sha256:api",
                    local_image_id="sha256:api",
                    labels={"org.opencontainers.image.revision": "abcdef012345"},
                ),
                "postgres": ContainerState(
                    "postgres",
                    exists=True,
                    image="postgres:16",
                    config_hash="h-pg",
                    managed=True,
                    status="running",
                    image_id="sha256:pg",
                    local_image_id="sha256:pg",
                ),
            }

        def observe(self, managed_label):
            return dict(self.state)

        def image_id(self, ref: str) -> str | None:
            # acme/web:<commit12> is on the box; acme/api:<commit12> is not.
            return {f"acme/web:{commit[:12]}": "sha256:built"}.get(ref)

    bundle_doc = {
        "containers": [
            {"name": "web", "image": "acme/web:latest", "type": "service", "config_hash": "h-web"},
            {"name": "api", "image": "acme/api:latest", "type": "service", "config_hash": "h-api"},
            {"name": "postgres", "image": "postgres:16", "type": "accessory", "config_hash": "h-pg"},
        ]
    }
    code, report = reconcile(load_bundle(bundle_doc), Fake())
    assert code == 0
    receipt = box_receipt.build_receipt(meta=_META, bundle=bundle_doc, report=report)
    jsonschema.validate(receipt, _RECEIPT_SCHEMA)
    rows = {c["name"]: c for c in receipt["containers"]}
    assert rows["web"]["commit"] == commit[:12]
    assert rows["web"]["commit_source"] == "label"
    assert rows["web"]["image"] == f"acme/web:{commit[:12]}"
    assert rows["web"]["image_ref"] == "acme/web:latest"
    # A commit tag that is not provably the running image is not claimed.
    assert rows["api"]["commit"] == "abcdef012345"
    assert rows["api"]["image"] == "acme/api:latest"
    assert rows["postgres"]["commit"] is None and rows["postgres"]["image"] == "postgres:16"

    # A webhook build stamps the new commit in place, without a deploy.
    path = box_receipt.receipt_path("production", tmp_path)
    box_receipt.write_receipt(receipt, path)
    new = "fedcba987654"
    assert (
        box_receipt.main(
            ["stamp", "--env", "production", "--name", "web", "--commit", new,
             "--image", f"acme/web:{new}", "--dir", str(tmp_path)]
        )
        == 0
    )
    stamped = json.loads(path.read_text())
    jsonschema.validate(stamped, _RECEIPT_SCHEMA)
    web = next(c for c in stamped["containers"] if c["name"] == "web")
    assert (web["commit"], web["image"], web["image_ref"]) == (new, f"acme/web:{new}", "acme/web:latest")
    assert web["commit_source"] == "label"
    assert web["config_hash"] == "h-web" and stamped["deployed_at"] == receipt["deployed_at"]
    assert not box_receipt.previous_path(path).exists(), "a stamp is not a deploy"
    # The plan's drift hash reads image_ref, so the stamp is not drift.
    from bay_cli import plan as planmod

    names = {"web", "api"}
    before = planmod.running_slice([{"box": "app-1", "receipt": receipt}], names)
    after = planmod.running_slice([{"box": "app-1", "receipt": stamped}], names)
    assert before["receipt_sha256"] == after["receipt_sha256"]
    assert planmod.running_commits([{"box": "app-1", "receipt": stamped}], names) == {
        "web": new,
        "api": "abcdef012345",
    }
    # `bay rollback --to` asks every box for its commit tags (docker image ls table).
    table = (
        "REPOSITORY   TAG            IMAGE ID       CREATED       SIZE\n"
        "acme/web     fedcba987654   1111aaaa2222   2 hours ago   90MB\n"
        "acme/web     latest         1111aaaa2222   2 hours ago   90MB\n"
        "acme/web     0123456789ab   3333bbbb4444   2 days ago    90MB\n"
        "acme/webx    aaaaaaaaaaaa   5555cccc6666   2 days ago    90MB\n"
    )

    def ls(argv, extra_env, cwd):
        assert argv[argv.index("-a") + 1] == "docker image ls acme/web"
        doc = {"plays": [{"tasks": [{"hosts": {
            "app-1": {"rc": 0, "stdout": table},
            "app-2": {"unreachable": True, "msg": "timed out"},
        }}]}]}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(doc), stderr="")

    cx = _fleet(tmp_path)
    assert receipts.list_commit_tags(cx, "production", "acme/web", run=ls) == {
        "app-1": ["0123456789ab", "fedcba987654"]
    }

    # Unknown container or no receipt: exit 1, nothing written.
    args = ["--commit", new, "--image", "x:1", "--dir", str(tmp_path)]
    assert box_receipt.main(["stamp", "--env", "production", "--name", "nope", *args]) == 1
    assert box_receipt.main(["stamp", "--env", "staging", "--name", "web", *args]) == 1


def test_receipt_commit_from_single_tag() -> None:
    """M120/03: no commit label, so the image's single own-repo commit tag names the commit."""
    from bay_reconcile.images import commit_from_tags

    tag = "157b8d58661b"
    other = "0123456789ab"

    def running(name: str, image_id: str, labels: dict[str, str] | None = None) -> ContainerState:
        return ContainerState(
            name,
            exists=True,
            image=f"acme/{name}:latest",
            config_hash=f"h-{name}",
            managed=True,
            status="running",
            image_id=image_id,
            local_image_id=image_id,
            labels=labels or {},
        )

    class Fake:
        def __init__(self) -> None:
            self.state = {
                # One commit tag in the container's own repo.
                "web": running("web", "sha256:web"),
                # Labelled: the label wins, the tags are not read.
                "api": running("api", "sha256:api", {"com.bay.commit": "abcdef012345"}),
                # Two different own commit tags: no answer, both listed.
                "two": running("two", "sha256:two"),
                # No commit tag at all (a 12-character tag that is not hex, too).
                "none": running("none", "sha256:none"),
                # The same commit under two repos: only the own repo counts.
                "same": running("same", "sha256:same"),
                # Only a foreign repo has a commit tag: it never counts.
                "foreign": running("foreign", "sha256:foreign"),
                # One own tag plus a foreign one: the own one names the commit.
                "mixed": running("mixed", "sha256:mixed"),
            }
            self.tags = {
                "sha256:web": [f"acme/web:{tag}", "acme/web:latest"],
                "sha256:api": ["acme/api:fedcba987654", "acme/api:latest"],
                "sha256:two": ["acme/two:111111111111", "acme/two:222222222222"],
                "sha256:none": ["acme/none:latest", "acme/none:release-2026", "acme/none:1a2b3c"],
                "sha256:same": [f"acme/same:{tag}", f"mirror/same:{tag}"],
                "sha256:foreign": [f"acme/web-app:{tag}", "acme/foreign:latest"],
                "sha256:mixed": [f"acme/mixed:{tag}", f"acme/other:{other}"],
            }

        def observe(self, managed_label):
            return dict(self.state)

        def image_id(self, ref: str) -> str | None:
            return None

        def image_tags(self, ref: str) -> list[str]:
            return self.tags.get(ref, [])

    names = ("web", "api", "two", "none", "same", "foreign", "mixed")
    bundle_doc = {
        "containers": [
            {"name": n, "image": f"acme/{n}:latest", "type": "service", "config_hash": f"h-{n}"}
            for n in names
        ]
    }
    code, report = reconcile(load_bundle(bundle_doc), Fake())
    assert code == 0
    receipt = box_receipt.build_receipt(meta=_META, bundle=bundle_doc, report=report)
    jsonschema.validate(receipt, _RECEIPT_SCHEMA)
    rows = {c["name"]: c for c in receipt["containers"]}
    assert (rows["web"]["commit"], rows["web"]["commit_source"]) == (tag, "tag")
    assert rows["web"]["commit_tags"] == [tag]
    # The tag is on the image the container runs: the receipt names it.
    assert rows["web"]["image"] == f"acme/web:{tag}"
    assert rows["web"]["image_ref"] == "acme/web:latest"
    assert (rows["api"]["commit"], rows["api"]["commit_source"]) == ("abcdef012345", "label")
    assert rows["api"]["commit_tags"] is None, "a labelled container lists no tags"
    assert (rows["two"]["commit"], rows["two"]["commit_source"]) == (None, None)
    assert rows["two"]["commit_tags"] == ["111111111111", "222222222222"]
    assert rows["two"]["image"] == "acme/two:latest"
    assert (rows["none"]["commit"], rows["none"]["commit_source"]) == (None, None)
    assert rows["none"]["commit_tags"] == []
    assert (rows["same"]["commit"], rows["same"]["commit_source"]) == (tag, "tag")
    assert rows["same"]["image"] == f"acme/same:{tag}"
    assert rows["same"]["commit_tags"] == [tag]
    # A foreign-repo 12-hex tag is ignored: no commit, and never the image.
    assert (rows["foreign"]["commit"], rows["foreign"]["commit_source"]) == (None, None)
    assert rows["foreign"]["commit_tags"] == []
    assert rows["foreign"]["image"] == "acme/foreign:latest"
    assert (rows["mixed"]["commit"], rows["mixed"]["commit_tags"]) == (tag, [tag])
    assert rows["mixed"]["image"] == f"acme/mixed:{tag}"

    # The pure rule, and a client that cannot list tags (an older fake): no fallback.
    assert commit_from_tags([f"a:{tag}", "a:LATEST", "a:ABCDEF012345"], "a:latest") == (
        tag,
        f"a:{tag}",
    )
    assert commit_from_tags([f"b:{tag}"], "a:latest") is None
    assert commit_from_tags([f"a:{tag}"], None) is None
    assert commit_from_tags(["a:0123456789abc"], "a:latest") is None  # 13 characters
    # Docker lists a Hub image without docker.io/library/.
    assert commit_from_tags([f"postgres:{tag}"], "docker.io/library/postgres:latest") == (
        tag,
        f"postgres:{tag}",
    )
    del Fake.image_tags
    _, report = reconcile(load_bundle(bundle_doc), Fake())
    assert report["state"]["web"]["commit"] is None
    assert report["state"]["web"]["commit_tags"] is None

    # bay plan and bay show read the source; a receipt from before 2.5 means label.
    from bay_cli import plan as planmod

    entries = [{"box": "app-1", "receipt": receipt}]
    names_ = {"web", "api", "two"}
    assert planmod.running_sources(entries, names_) == {"web": "tag", "api": "label", "two": None}
    old = {"containers": [{"name": "web", "commit": "abcdef012345"}]}
    assert planmod.running_sources([{"box": "app-1", "receipt": old}], {"web"}) == {
        "web": "label"
    }


def test_running_code_finds_the_pin_among_commit_tags() -> None:
    """M120 review: two own commit tags, the pin among them, reads as the pin (source tag)."""
    from bay_cli import plan as planmod

    pin = "157b8d58661b" + "0" * 28
    row = {"name": "web", "commit": None, "commit_source": None, "action": "noop"}
    with_pin = {"containers": [{**row, "commit_tags": ["0123456789ab", pin[:12]]}]}
    without = {"containers": [{**row, "commit_tags": ["0123456789ab", "111111111111"]}]}
    entries = [{"box": "app-1", "receipt": with_pin}]
    assert planmod.running_commits(entries, {"web"}, pin=pin) == {"web": pin[:12]}
    assert planmod.running_sources(entries, {"web"}, pin=pin) == {"web": "tag"}
    assert planmod.unknown_code(entries, {"web"}, pin=pin) == []
    assert planmod.running_code(entries, {"web"}, pin=pin)["web"]["commit"] == pin[:12]
    # No pin given: unknown, as before.
    assert planmod.running_commits(entries, {"web"}) == {"web": None}
    assert planmod.unknown_code(entries, {"web"}) == [("web", "app-1")]
    # The pin is not among them: unknown.
    entries = [{"box": "app-1", "receipt": without}]
    assert planmod.running_commits(entries, {"web"}, pin=pin) == {"web": None}
    assert planmod.running_sources(entries, {"web"}, pin=pin) == {"web": None}
    assert planmod.unknown_code(entries, {"web"}, pin=pin) == [("web", "app-1")]
    # A receipt from before commit_tags: unknown.
    entries = [{"box": "app-1", "receipt": {"containers": [row]}}]
    assert planmod.running_commits(entries, {"web"}, pin=pin) == {"web": None}


# ── the Ansible wiring ───────────────────────────────────────────────────


_PASS_BLOCK = "Reconcile the containers and record the result"


def _top() -> list[dict]:
    return yaml.safe_load(_RECONCILE_TASKS.read_text())


def _tasks() -> list[dict]:
    """The pass block's children, in order: where every receipt task lives."""
    return next(t for t in _top() if t.get("name") == _PASS_BLOCK)["block"]


def _task(name: str) -> dict:
    for task in _tasks():
        if task.get("name") == name:
            return task
    raise AssertionError(name)


def test_receipt_task_runs_after_the_pass_as_root_and_never_in_check_mode() -> None:
    names = [t.get("name") for t in _tasks()]
    block = _task("Write the deploy receipt")
    assert names.index("Write the deploy receipt") > names.index("Run server-side reconciler")
    assert block["become"] is True and block["become_user"] == "root"
    when = " ".join(block["when"])
    assert "_reconcile_result is not skipped" in when
    assert "rc is defined" not in when
    assert "container_lifecycle_only" in when and "bay_reconciler_plan_only" in when
    write = block["block"][1]["ansible.builtin.command"]["argv"]
    assert write[:3] == ["python3", "-m", "bay_reconcile.receipt"]
    assert "--dir" not in write, "the helper's RECEIPTS_DIR is the one definition"
    assert block["rescue"], "an unwritable receipt must warn, not fail a finished deploy"


def test_the_role_and_the_cli_use_one_receipts_path() -> None:
    mkdir = _task("Write the deploy receipt")["block"][0]["ansible.builtin.file"]
    assert mkdir["path"] == str(box_receipt.RECEIPTS_DIR) == "/var/lib/bay/receipts"
    assert "receipts_dir" not in (_REPO / "roles/container_lifecycle/defaults/main.yml").read_text()


def test_the_bundle_is_removed_on_every_path() -> None:
    """The bundle holds resolved secrets: its removal must sit in `always:`."""
    top = _top()
    names = [t.get("name") for t in top]
    assert "Remove reconcile bundle (contains resolved env)" not in names, "not a plain task"
    wrapper = top[names.index(_PASS_BLOCK)]
    assert wrapper["block"][0]["name"].startswith("Write reconcile bundle"), (
        "the block must open with the bundle write, so any later failure is covered"
    )
    always = wrapper["always"]
    assert always[0]["name"] == "Remove reconcile bundle (contains resolved env)"
    assert always[0]["ansible.builtin.file"] == {
        "path": "{{ stack_dir }}/.reconcile-bundle.json",
        "state": "absent",
    }
    inner = [t.get("name") for t in wrapper["block"]]
    # The deliberate failure is inside the block, so always: still runs after it.
    assert "Stop the deploy when the reconciler failed" in inner


def test_a_failed_pass_writes_the_receipt_then_still_fails_the_deploy() -> None:
    run = _task("Run server-side reconciler")
    assert run["failed_when"] is False
    names = [t.get("name") for t in _tasks()]
    stop = _task("Stop the deploy when the reconciler failed")
    assert names.index("Stop the deploy when the reconciler failed") == (
        names.index("Write the deploy receipt") + 1
    )
    assert "_reconcile_result.rc != 0" in stop["when"]
    assert "_reconcile_result is not skipped" in stop["when"]


# ── bay status --json ────────────────────────────────────────────────────


def test_status_json_schema(tmp_path: Path, monkeypatch) -> None:
    cx = _fleet(tmp_path, envs=("production", "staging"))
    box_dir = tmp_path / "box"
    box_receipt.write_receipt(
        box_receipt.build_receipt(meta=_META, bundle=_BUNDLE, report=_REPORT),
        box_receipt.receipt_path("production", box_dir),
    )
    fake = _fake_ssh(box_dir, boxes={"app-1": "local", "app-2": "unreachable"})
    monkeypatch.setattr(receipts, "_default_runner", fake)

    result = CliRunner().invoke(app, ["--fleet", str(cx.fleet_root), "status", "--json"])
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    jsonschema.validate(doc, _SCHEMA)

    assert doc["status_version"] == 2
    assert doc["fleet"]["root"] == str(cx.fleet_root)
    assert doc["fleet"]["source"] == "--fleet"
    assert set(doc["framework"]) == {"version", "path"}
    assert doc["framework"]["version"]  # bay_version from version.yml
    boxes = {(b["env"], b["box"]): b for b in doc["boxes"]}
    assert boxes[("production", "app-1")]["receipt"]["result"] == "ok"
    assert boxes[("production", "app-2")]["error"].startswith("unreachable")
    # staging has no receipt file: no receipt, and that is not an error
    assert boxes[("staging", "app-1")] == {
        "env": "staging",
        "box": "app-1",
        "receipt": None,
        "error": None,
    }


def test_status_json_env_and_no_remote(tmp_path: Path, monkeypatch) -> None:
    cx = _fleet(tmp_path, envs=("production", "staging"))
    calls: list = []
    monkeypatch.setattr(receipts, "_default_runner", _fake_ssh(tmp_path / "box", calls=calls))

    one = CliRunner().invoke(
        app, ["--fleet", str(cx.fleet_root), "status", "--json", "--env", "staging"]
    )
    assert one.exit_code == 0, one.output
    assert {b["env"] for b in json.loads(one.stdout)["boxes"]} == {"staging"}
    assert len(calls) == 1

    none = CliRunner().invoke(
        app, ["--fleet", str(cx.fleet_root), "status", "--json", "--no-remote"]
    )
    assert none.exit_code == 0, none.output
    doc = json.loads(none.stdout)
    jsonschema.validate(doc, _SCHEMA)
    assert doc["boxes"] == [] and len(calls) == 1


def test_status_json_survives_an_ansible_failure(tmp_path: Path) -> None:
    cx = _fleet(tmp_path)

    def broken(argv, extra_env, cwd):
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="ERROR! no inventory")

    doc = receipts.status_document(cx, run=broken)
    jsonschema.validate(doc, _SCHEMA)
    assert doc["boxes"][0]["box"] is None
    assert "no inventory" in doc["boxes"][0]["error"]


def test_deploy_extra_vars_are_typed_json(tmp_path: Path) -> None:
    cx = _fleet(tmp_path)  # not a git repo of its own? it sits in tmp, so no git
    flag, payload = receipts.deploy_extra_vars(cx)
    assert flag == "-e"
    data = json.loads(payload)
    assert set(data) == {
        "bay_receipt_fleet_commit",
        "bay_receipt_fleet_dirty",
        "bay_receipt_framework_commit",
    }
    assert data["bay_receipt_fleet_commit"] is None and data["bay_receipt_fleet_dirty"] is None


# ── missing-secret check ─────────────────────────────────────────────────

_SENTINEL = "sentinel_value_that_must_never_be_printed"

_SERVICES = {
    "services": {
        "my-app": {
            "image": "x:1",
            "env": {"secret": ["SESSION_SECRET", "API_KEY"]},
            "database": {"accessory": "postgres"},
            "middleware": {
                "basic_auth": {
                    "credentials": [
                        {"username": "ops", "password": "{{ secrets.MYAPP_BASIC_AUTH }}"}
                    ]
                }
            },
        },
        "builder": {
            "build": {
                "repo": "git@example.com:a/b.git",
                "secrets": {"npmrc": "{{ secrets.NPMRC }}"},
                "token": "{{ secrets.GIT_TOKEN }}",
            },
        },
    },
    "accessories": {
        "postgres": {
            "image": "postgres:16",
            "env": {"secret": {"POSTGRES_PASSWORD": "POSTGRES_PASSWORD"}},
        },
    },
}

# Present: MY_APP_SESSION_SECRET and POSTGRES_PASSWORD, both holding the sentinel.
# Missing: GIT_TOKEN, MY_APP_API_KEY, MY_APP_POSTGRES_PASSWORD, MYAPP_BASIC_AUTH, NPMRC.
_VAULT = {"secrets": {"MY_APP_SESSION_SECRET": _SENTINEL, "POSTGRES_PASSWORD": _SENTINEL}}
_EXPECTED_MISSING = [
    "GIT_TOKEN",
    "MYAPP_BASIC_AUTH",
    "MY_APP_API_KEY",
    "MY_APP_POSTGRES_PASSWORD",
    "NPMRC",
]
# `bay validate` leaves build.token to _validate_build_tokens, so one missing
# name fails validation once.
_VALIDATE_MISSING = 4


def _secret_fleet(tmp_path: Path, *, password: bool = True) -> Context:
    cx = _fleet(tmp_path)
    cx.services_file.write_text(yaml.safe_dump(_SERVICES))
    (cx.group_vars / "production").mkdir()
    cx.secrets_file("production").write_text("$ANSIBLE_VAULT;1.1;AES256\n6162636465\n")
    if password:
        cx.vault_pass.write_text("not-the-sentinel\n")
    return cx


def _fake_decrypt(monkeypatch) -> list:
    seen: list = []

    def run(argv, **kwargs):
        seen.append(argv)
        assert Path(argv[0]).name == "ansible-vault" and argv[1] == "decrypt"
        assert "--output=-" in argv
        return subprocess.CompletedProcess(argv, 0, stdout=yaml.safe_dump(_VAULT), stderr="")

    monkeypatch.setattr(secrets_check.subprocess, "run", run)
    return seen


def test_missing_secret_check_prints_names_only(tmp_path: Path, monkeypatch, capsys) -> None:
    cx = _secret_fleet(tmp_path)
    seen = _fake_decrypt(monkeypatch)

    found = secrets_check.missing_secrets(cx, "production")
    assert [m.name for m in found] == _EXPECTED_MISSING
    assert _SENTINEL not in repr(found)
    assert all(_SENTINEL not in a for argv in seen for a in argv), "never on argv"

    human = CliRunner().invoke(
        app, ["--fleet", str(cx.fleet_root), "secret", "missing", "production"]
    )
    as_json = CliRunner().invoke(
        app, ["--fleet", str(cx.fleet_root), "secret", "missing", "production", "--json"]
    )
    assert human.exit_code == 1 and as_json.exit_code == 1
    for result in (human, as_json):
        assert _SENTINEL not in result.stdout
        assert _SENTINEL not in result.stderr
        assert _SENTINEL not in result.output
    for name in _EXPECTED_MISSING:
        assert name in human.stdout
    doc = json.loads(as_json.stdout)
    assert doc["checked"] is True
    assert [m["name"] for m in doc["missing"]] == _EXPECTED_MISSING
    assert _SENTINEL not in json.dumps(doc)

    from bay_cli.commands.validate import ValidationResult, _validate_secret_names

    result = ValidationResult()
    _validate_secret_names(cx.fleet_root, _REPO, "production", _SERVICES, {}, result)
    messages = " ".join(result.failed + result.passed + result.warnings)
    assert _SENTINEL not in messages
    assert len(result.failed) == _VALIDATE_MISSING
    assert "NPMRC" in messages and "MY_APP_API_KEY" in messages
    assert "GIT_TOKEN" not in messages
    captured = capsys.readouterr()
    assert _SENTINEL not in captured.out and _SENTINEL not in captured.err


def test_missing_secret_check_without_a_vault_password_warns(tmp_path: Path) -> None:
    cx = _secret_fleet(tmp_path, password=False)
    result = CliRunner().invoke(
        app, ["--fleet", str(cx.fleet_root), "secret", "missing", "production", "--json"]
    )
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    assert doc == {
        "env": "production",
        "checked": False,
        "warning": "cannot check: no vault password",
        "missing": [],
    }

    from bay_cli.commands.validate import ValidationResult, _validate_secret_names

    vr = ValidationResult()
    _validate_secret_names(cx.fleet_root, _REPO, "production", _SERVICES, {}, vr)
    assert vr.failed == []
    assert any("cannot check: no vault password" in w for w in vr.warnings)


def test_validate_reuses_the_vault_the_yaml_pass_decrypted(tmp_path: Path, monkeypatch) -> None:
    cx = _secret_fleet(tmp_path)

    def no_decrypt(*a, **k):
        raise AssertionError("must not decrypt twice")

    monkeypatch.setattr(secrets_check.subprocess, "run", no_decrypt)
    from bay_cli.commands.validate import ValidationResult, _validate_secret_names

    vr = ValidationResult()
    _validate_secret_names(
        cx.fleet_root,
        _REPO,
        "production",
        _SERVICES,
        {"group_vars/production/secrets.yml": _VAULT},
        vr,
    )
    assert len(vr.failed) == _VALIDATE_MISSING


def test_a_yaml_error_in_the_vault_never_quotes_it(tmp_path: Path, monkeypatch) -> None:
    cx = _secret_fleet(tmp_path)

    def bad(argv, **kwargs):
        return subprocess.CompletedProcess(
            argv, 0, stdout=f"secrets: [{_SENTINEL}\n  : :", stderr=""
        )

    monkeypatch.setattr(secrets_check.subprocess, "run", bad)
    with pytest.raises(secrets_check.SecretsUncheckable) as exc:
        secrets_check.vault_names(cx, "production")
    assert _SENTINEL not in str(exc.value)
    assert exc.value.__cause__ is None
