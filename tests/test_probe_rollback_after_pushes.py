"""PROBE (verify only): plain ``bay rollback`` after code-only pushes in branch mode.

Suspicion (v2.27.0, where nobody runs a pin-only ``bay up`` after a push any more):
after ``bay up`` at commit A and the pushes B, C, D that the box deployed (the lock
is untouched), a plain ``bay rollback``

  (a) goes to the code in ``previous.containers`` (what ran BEFORE the ``bay up`` at A),
      not to C, the last good push;
  (b) when the image of that old commit is not on the box, keeps the running code D,
      moves only the config pin back, and still freezes the env;
  (c) says nothing about the pushes that were deployed since the last ``bay up``.

Every test asserts what the code REALLY does (and prints it; run with ``-s``). A test
passes when the suspected behaviour is real. Nothing in src/ or roles/ is changed.

The fake box: a recording deployer that runs ``bay_reconcile.codepin.plan_moves`` on the
code targets ``bay up`` sends, against a fake image store, and stamps the receipt with
the commit the box runs afterwards (a push stamps it the same way, see ``_stamp``).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_plan_up import (  # noqa: E402,F401  (fixtures are used by name)
    FakeBox,
    _build_app,
    _git_identity,
    _Images,
    _push_code,
    _stamp,
    box,
    cli,
    do_up,
    edit_app,
    fake_host,
    git,
    lock_of,
    world,
)

from bay_cli import apply as applymod  # noqa: E402
from bay_cli.context import Context  # noqa: E402
from bay_reconcile import codepin  # noqa: E402
from bay_reconcile import receipt as box_receipt  # noqa: E402

REPO = "app/webapp"


class Scenario:
    """Commits and the fake image store of one probe run."""

    def __init__(self) -> None:
        self.z = self.y = self.a = ""
        self.pushes: dict[str, str] = {}  # "B" | "C" | "D" -> commit
        self.images = _Images({})
        self.targets: list[Any] = []

    def add_image(self, commit: str) -> None:
        self.images.ids[f"{REPO}:{commit[:12]}"] = f"sha256:{commit[:12]}"
        self.images.ids[f"{REPO}:latest"] = f"sha256:{commit[:12]}"

    def drop_image(self, commit: str) -> None:
        self.images.ids.pop(f"{REPO}:{commit[:12]}", None)


def _install_deployer(
    monkeypatch: pytest.MonkeyPatch, box: FakeBox, sc: Scenario
) -> None:
    """A deploy that runs the box side of the code targets and re-stamps the receipt."""

    def deploy(
        cx: Context,
        box_env: str,
        *,
        config_files_root: Path | None = None,
        code_targets: Any = None,
        **kw: Any,
    ) -> None:
        sc.targets.append(code_targets)
        before = (box.receipts.get(box_env) or {}).get("containers") or []
        ran = next((c.get("commit") for c in before if c["name"] == "webapp"), None)
        box.deploy(cx, box_env, config_files_root=config_files_root, **kw)
        stamped = ran  # no target (or a kept move): the container keeps its code
        if code_targets:
            rows = [
                {**dict(t), "name": n, "image": f"{REPO}:latest"}
                for n, t in code_targets.items()
            ]
            moves = codepin.plan_moves(rows, sc.images)
            box.receipts[box_env]["code_moves"] = box_receipt._code_moves(
                [m.to_dict() for m in moves]
            )
            for m in moves:
                if m.status in ("retag", "noop") and m.name == "webapp":
                    stamped = str(code_targets[m.name]["commit"])[:12]
        if stamped:
            _stamp(box, "webapp", stamped)

    monkeypatch.setattr(applymod, "default_deploy", deploy)


def _push(world: dict[str, Path], box: FakeBox, sc: Scenario, label: str) -> str:
    """A code-only push the box deploys: image tagged, receipt stamped, lock untouched."""
    lock_before = json.dumps(lock_of(world), sort_keys=True)
    commit = _push_code(world, f"code {label}")
    sc.add_image(commit)
    _stamp(box, "webapp", commit)
    sc.pushes[label] = commit
    assert json.dumps(lock_of(world), sort_keys=True) == lock_before  # a push never moves the lock
    return commit


def build_scenario(
    world: dict[str, Path],
    box: FakeBox,
    monkeypatch: pytest.MonkeyPatch,
    *,
    target_image_on_box: bool,
) -> Scenario:
    """bay up at Z, a push Y, bay up at A (config), then pushes B, C, D."""
    sc = Scenario()
    _install_deployer(monkeypatch, box, sc)

    sc.z = _build_app(world)  # config + code Z
    sc.add_image(sc.z)
    assert do_up(world)["result"] == "ok"
    _stamp(box, "webapp", sc.z)

    # A push after the first up: the box deployed code Y under the pin Z.
    sc.y = _push_code(world, "code Y")
    sc.add_image(sc.y)
    _stamp(box, "webapp", sc.y)

    # The second bay up, at A (a settings change). It records what ran before it: Y.
    sc.a = edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    sc.add_image(sc.a)
    assert do_up(world)["result"] == "ok"
    record = lock_of(world)["envs"]["production"]
    assert record["commit"] == sc.a
    assert record["previous"]["commit"] == sc.z
    assert record["previous"]["containers"]["webapp"]["commit"] == sc.y[:12]
    _stamp(box, "webapp", sc.a)

    # Pushes B, C, D: deployed by the box. The lock stays at A / previous Z.
    for label in ("B", "C", "D"):
        _push(world, box, sc, label)
    after = lock_of(world)["envs"]["production"]
    assert after["commit"] == sc.a and after["previous"]["commit"] == sc.z
    assert box.container("webapp")["commit"] == sc.pushes["D"][:12]

    if not target_image_on_box:
        # The prune removed every image that no container uses: all but D's.
        for c in (sc.z, sc.y, sc.a, sc.pushes["B"], sc.pushes["C"]):
            sc.drop_image(c)
        sc.images.ids[f"{REPO}:latest"] = f"sha256:{sc.pushes['D'][:12]}"
    # The ancestry the story needs: Z < Y < A < B < C < D.
    chain = [sc.z, sc.y, sc.a, sc.pushes["B"], sc.pushes["C"], sc.pushes["D"]]
    for older, newer in zip(chain, chain[1:], strict=False):
        git(world["app"], "merge-base", "--is-ancestor", older, newer)
    return sc


def _show(title: str, sc: Scenario, doc: dict[str, Any], lock: dict[str, Any], run: str) -> None:
    names = {
        sc.z[:12]: "Z",
        sc.y[:12]: "Y",
        sc.a[:12]: "A",
        **{c[:12]: k for k, c in sc.pushes.items()},
    }

    def n(text: Any) -> Any:
        out = json.dumps(text)
        for sha, name in names.items():
            out = out.replace(sha, f"<{name}>")
        for sha, name in names.items():  # a full sha starts with the short one
            out = out.replace(f"<{name}>" + "", f"<{name}>")
        return out

    rec = lock["envs"]["production"]
    print(f"\n=== {title}")
    print("code target (code_targets):", n(doc["code_targets"]))
    print("new pin (commit):", n(doc["commit"]), " previous_commit:", n(doc["previous_commit"]))
    print("frozen:", doc["frozen"], " lock frozen:", rec.get("frozen"),
          " frozen_commit:", n(rec.get("frozen_commit")))
    print("verdict:", doc.get("verdict"), " result:", doc["result"])
    print("steps:", n([(s.get("kind"), s.get("action"), s.get("container")) for s in doc["steps"]]))
    print("notes:", n(doc["notes"]))
    print("code_kept:", n(doc["code_kept"]))
    print("box now runs:", n(run))


def test_plain_rollback_targets_code_before_last_up_not_last_push(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(a) + case 1: the target image is on the box. The code goes to Y, not C."""
    sc = build_scenario(world, box, monkeypatch, target_image_on_box=True)
    c, d = sc.pushes["C"], sc.pushes["D"]

    result = cli(world, "rollback", "--json")
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    running = box.container("webapp")["commit"]
    _show("case 1: image of the target is on the box", sc, doc, lock_of(world), running)

    # The code target is the commit that ran before the up at A (Y): older than A,
    # older than every push B, C, D. It is not C.
    assert doc["code_targets"] == {"webapp": {"commit": sc.y[:12], "strict": False}}
    assert doc["code_targets"]["webapp"]["commit"] != c[:12]
    assert running == sc.y[:12]  # the box really runs Y now: two pushes of work (B, C) are gone
    assert doc["code_kept"] == []
    # The config pin goes back to Z (the pin before A), a swap of the two pins.
    assert (doc["commit"], doc["previous_commit"]) == (sc.z, sc.a)
    # The env is frozen at the commit it went to (Z).
    rec = lock_of(world)["envs"]["production"]
    assert doc["frozen"] is True
    assert (rec["frozen"], rec["frozen_commit"]) == (True, sc.z)
    # previous now names A as the pin and D as the code that ran before the rollback.
    assert rec["previous"]["commit"] == sc.a
    assert rec["previous"]["containers"]["webapp"]["commit"] == d[:12]


def test_plain_rollback_keeps_bad_code_and_freezes_when_target_image_is_gone(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(b) + case 2: the image of Y is not on the box. D keeps running, config goes back, frozen."""
    sc = build_scenario(world, box, monkeypatch, target_image_on_box=False)
    d = sc.pushes["D"]

    result = cli(world, "rollback", "--json")
    assert result.exit_code == 0, result.output  # no error, no warning exit code
    doc = json.loads(result.stdout)
    running = box.container("webapp")["commit"]
    _show("case 2: image of the target is NOT on the box", sc, doc, lock_of(world), running)

    # The target was Y; the box could not move to it.
    assert doc["code_targets"] == {"webapp": {"commit": sc.y[:12], "strict": False}}
    assert doc["code_kept"] == [
        {
            "box": fake_host("box-1"),
            "container": "webapp",
            "reason": f"{REPO}:{sc.y[:12]} is not on this box",
        }
    ]
    assert f"code: kept webapp ({REPO}:{sc.y[:12]} is not on this box)" in doc["notes"]
    assert running == d[:12]  # the bad code D still runs
    # The config pin still went back to Z ...
    assert (doc["commit"], doc["previous_commit"]) == (sc.z, sc.a)
    # ... and the env is frozen: later pushes (a fix) build but do not deploy.
    rec = lock_of(world)["envs"]["production"]
    assert doc["frozen"] is True
    assert (rec["frozen"], rec["frozen_commit"]) == (True, sc.z)
    # The exit code is 0 and the result is ok: the half rollback is not a failure.
    assert doc["result"] == "ok"


def test_plain_rollback_text_says_nothing_about_pushes_since_last_up(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(c) + case 3: the text of a plain rollback names no push, not even the code target."""
    sc = build_scenario(world, box, monkeypatch, target_image_on_box=True)

    result = cli(world, "rollback")  # the text form an operator sees
    assert result.exit_code == 0, result.output  # the same exit code as a rollback with no pushes
    text = result.output
    print("\n=== case 3: text output of a plain rollback after pushes B, C, D\n" + text)

    # No push (B, C, D) is named. The code target Y is not named either: the text
    # shows the two pins, the freeze note and a count of applied container changes.
    for label, commit in sc.pushes.items():
        assert commit[:7] not in text, f"push {label} is named in the output"
    assert sc.y[:7] not in text
    lowered = text.lower()
    for word in ("pushed", "since the last bay up", "deployed since", "newer code", "code at"):
        assert word not in lowered
    assert "frozen at" in lowered  # the one generic line about a push: it will not deploy

    # The JSON form of a second (swapping) rollback has no note or step that names a push.
    again = cli(world, "rollback", "--json")
    assert again.exit_code == 0, again.output
    doc = json.loads(again.stdout)
    blob = json.dumps({"notes": doc["notes"], "steps": doc["steps"]})
    for commit in sc.pushes.values():
        assert commit[:12] not in blob


def test_plain_rollback_text_with_missing_image_only_says_code_kept(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(b) + (c) in the text: one `code: kept` line, exit 0, nothing that says D still runs."""
    sc = build_scenario(world, box, monkeypatch, target_image_on_box=False)

    result = cli(world, "rollback")
    assert result.exit_code == 0, result.output
    text = result.output
    print("\n=== case 2, text output of a plain rollback (image of the target gone)\n" + text)

    assert f"code: kept webapp ({REPO}:{sc.y[:12]} is not on this box)" in " ".join(text.split())
    assert "frozen at" in text
    assert box.container("webapp")["commit"] == sc.pushes["D"][:12]
    for commit in sc.pushes.values():
        assert commit[:7] not in text
    assert "half" not in text.lower() and "still runs" not in text.lower()
