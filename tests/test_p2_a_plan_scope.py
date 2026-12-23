"""Plan and scope regressions (audit 2026-12-23, pair 2, slice A: P2-02a to P2-14).

The fakes are those of test_plan_up: a throwaway fleet repo and app repo, a fake
box that serves the receipt the fake deploy left. No network, no SSH. The
group_vars tests run the real ``ansible-inventory --list`` on a scratch fleet.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_plan_up import (  # noqa: E402,F401  (fixtures are used by name)
    FLEET_TOML,
    PLAN_SCHEMA,
    SENTINEL,
    TWO_BOX_ENVS,
    TWO_BOXES,
    FakeBox,
    _build_app,
    _code_deploys,
    _git_identity,
    _in_fleet,
    _push_code,
    _recompile,
    _stamp,
    box,
    cli,
    commit_all,
    cx_of,
    do_up,
    edit_app,
    fake_host,
    git,
    lock_of,
    make,
    project,
    world,
)

from bay_cli import apply as applymod  # noqa: E402
from bay_cli import boxvars, fleetsync, gitrepo, lockfile  # noqa: E402
from bay_cli import plan as planmod  # noqa: E402
from bay_cli import scope as scopemod  # noqa: E402
from bay_cli.context import Context  # noqa: E402
from bay_cli.errors import BayError  # noqa: E402

STAGING = '\n[deploy.staging]\nbox = "box-2"\ndomain = "webapp-staging.example.com"\n'
OPEN = "0.0.0.0/0"


# ── helpers ─────────────────────────────────────────────────────────────────


def make_env(world: dict[str, Path], **kw: Any) -> dict[str, Any]:
    ats = kw.pop("ats", None)
    extra = {"ats": ats} if ats is not None else {}
    return planmod.make_env_plan(cx_of(world), planmod.PlanOptions(**kw), cwd=world["app"], **extra)


def up_env(world: dict[str, Path], **kw: Any) -> dict[str, Any]:
    flags = {k: kw.pop(k) for k in ("force", "reason", "plan_id") if k in kw}
    return applymod.up_env(cx_of(world), planmod.PlanOptions(**kw), cwd=world["app"], **flags)


def steps_of(plan: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [s for s in plan["steps"] if s["kind"] == kind]


def risks(steps: list[dict[str, Any]]) -> set[tuple[str, str]]:
    return {(s["kind"], s["risk"]) for s in steps}


def secrets_file(fleet: Path, box_env: str, *names: str) -> None:
    path = fleet / "group_vars" / box_env / "secrets.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"secrets": {n: SENTINEL for n in names}}))


ALL_SECRETS = (
    "WEBAPP_SESSION_SECRET",
    "WEBAPP_POSTGRES_PASSWORD",
    "WEBAPP_STAGING_SESSION_SECRET",
    "WEBAPP_STAGING_POSTGRES_PASSWORD",
)


def set_fleet_doc(world: dict[str, Path], old: str, new: str, message: str) -> None:
    path = world["fleet"] / "bay.fleet.toml"
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new, 1))
    commit_all(world["fleet"], message)


def one_env_two_boxes(world: dict[str, Path], *, staging_secrets: bool = True) -> None:
    """One box env: production on box-1 (group one), staging on box-2 (group two)."""
    (world["fleet"] / "bay.fleet.toml").write_text(TWO_BOXES)
    if staging_secrets:
        secrets_file(world["fleet"], "production", *ALL_SECRETS)
    commit_all(world["fleet"], "two boxes")
    _recompile(world, "compile two boxes")
    path = world["app"] / "bay.toml"
    path.write_text(path.read_text() + STAGING)
    commit_all(world["app"], "add staging")
    git(world["app"], "push", "-q", "origin", "main")


def two_box_envs(world: dict[str, Path]) -> None:
    """Two box envs: production (box-1) and edge (box-2), staging on box-2, no database."""
    (world["fleet"] / "bay.fleet.toml").write_text(TWO_BOX_ENVS)
    (world["fleet"] / "hosts" / "edge").write_text(f"[edge]\n{fake_host('box-2')}\n")
    secrets_file(world["fleet"], "edge", *ALL_SECRETS)
    commit_all(world["fleet"], "two box envs")
    _recompile(world, "compile two box envs")
    edit_app(world, 'needs = ["postgres"]\n', "")
    path = world["app"] / "bay.toml"
    path.write_text(path.read_text() + STAGING)
    commit_all(world["app"], "add staging")
    git(world["app"], "push", "-q", "origin", "main")


# ── P2-02a: a committed allowlist change ────────────────────────────────────


def test_a_committed_allowlist_change_needs_an_approval(
    world: dict[str, Path], box: FakeBox
) -> None:
    do_up(world)
    assert make(world)["steps"] == []
    set_fleet_doc(world, "100.64.0.0/10", OPEN, "open the allowlist")

    for plan in (make(world), make_env(world)):
        (step,) = steps_of(plan, "tailnet")
        assert (step["action"], step["risk"], step["resource"]) == ("update", "shared", "allowlist")
        assert "from 100.64.0.0/10 to 0.0.0.0/0" in step["reason"]
        assert (plan["verdict"], plan["exit_code"]) == ("approve", 10)
        jsonschema.validate(plan, PLAN_SCHEMA)
    with pytest.raises(applymod.Refused, match="no approval"):
        do_up(world)
    assert do_up(world, force=True, reason="test")["result"] == "ok"
    assert make(world)["steps"] == []  # pinned now: no step again


def test_an_uncommitted_allowlist_change_is_one_step(world: dict[str, Path], box: FakeBox) -> None:
    do_up(world)
    path = world["fleet"] / "bay.fleet.toml"
    path.write_text(path.read_text().replace("100.64.0.0/10", OPEN))
    assert len(steps_of(make(world), "tailnet")) == 1


@pytest.mark.parametrize(
    ("old", "new", "words"),
    [
        (None, [], "from not set to empty"),
        ([], None, "from empty to not set"),
        (None, ["100.64.0.0/10"], "from not set to 100.64.0.0/10"),
        (["100.64.0.0/10"], ["100.64.0.0/10", OPEN], "to 100.64.0.0/10, 0.0.0.0/0"),
        (["100.64.0.0/10", "192.0.2.0/24"], ["192.0.2.0/24", "100.64.0.0/10"], None),
        (None, None, None),
        ([], [], None),
    ],
)
def test_allowlist_compare(old: Any, new: Any, words: str | None) -> None:
    def data(value: Any) -> dict[str, Any]:
        return {} if value is None else {"tailnet_allowlist": value}

    steps = planmod.diff_steps(
        data(old), data(new), project="webapp", mine=set(), resources=set(), running=set()
    )
    if words is None:
        assert steps == []
    else:
        assert risks(steps) == {("tailnet", "shared")} and words in steps[0]["reason"]


def test_the_allowlist_step_deploys_every_box_and_names_the_other_box_envs(
    world: dict[str, Path], box: FakeBox
) -> None:
    two_box_envs(world)
    do_up(world, env="production")
    set_fleet_doc(world, "100.64.0.0/10", OPEN, "open the allowlist")
    for plan in (make(world, env="production"), make_env(world, env="production")):
        assert steps_of(plan, "tailnet")
        (note,) = [n for n in plan["notes"] if "tailnet allowlist is for every box" in n]
        assert "`bay deploy edge`" in note
    scope = make(world, env="production")["scope"]
    assert scope["all_boxes"] is True and scope["why"] == scopemod.WHY_TAILNET


# ── P2-03: a scoped bay up and the boxes it skips ───────────────────────────


def test_a_change_of_two_envs_takes_the_boxes_of_both(world: dict[str, Path], box: FakeBox) -> None:
    one_env_two_boxes(world)
    do_up(world, env="production", force=True, reason="first")
    do_up(world, env="staging", force=True, reason="first")
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    plan = make(world, env="production")
    assert {s["container"] for s in steps_of(plan, "container")} == {"webapp", "webapp-staging"}
    assert plan["scope"]["boxes"] == ["box-1", "box-2"]
    assert plan["scope"]["reasons"]["box-2"] == "planned step"


RENAMED = ('volume = "data"', 'volume = "files"')


def test_a_box_that_lags_shows_the_destructive_step_it_missed(
    world: dict[str, Path], box: FakeBox
) -> None:
    """A volume rename approved for staging must not reach production with no approval."""
    two_box_envs(world)
    do_up(world, env="production")
    do_up(world, env="staging")
    before = box.receipts["production"]["fleet_commit"]
    edit_app(world, *RENAMED)
    done = do_up(world, env="staging", force=True, reason="the staging data is test data")
    assert done["result"] == "ok" and box.deploys[-1] == "edge"

    for plan in (make(world, env="production"), make_env(world, env="production")):
        late = [s for s in plan["steps"] if planmod.BEHIND_WORDS in s["reason"]]
        volume = [s for s in late if s["risk"] == "destructive"]
        assert volume, plan["steps"]
        assert any("data" in f"{s['resource']} {s['reason']}" for s in volume)
        assert all(f"box box-1 still runs fleet commit {before[:12]}" in s["reason"] for s in late)
        # Only the containers of that box: staging ran its deploy.
        assert {s["container"] for s in late} == {"webapp"}
        assert plan["verdict"] == "approve"
        jsonschema.validate(plan, PLAN_SCHEMA)
    with pytest.raises(applymod.Refused, match="no approval"):
        do_up(world, env="production")

    do_up(world, env="production", force=True, reason="the volume is empty")
    assert make(world, env="production")["steps"] == []


@pytest.mark.parametrize("case", ["no receipt", "unknown commit", "no remote", "not a commit"])
def test_a_lag_bay_cannot_read_adds_no_step(
    world: dict[str, Path], box: FakeBox, case: str
) -> None:
    two_box_envs(world)
    do_up(world, env="production")
    do_up(world, env="staging")
    edit_app(world, *RENAMED)
    do_up(world, env="staging", force=True, reason="test data")
    opts: dict[str, Any] = {"env": "production"}
    if case == "no receipt":
        del box.receipts["production"]
    elif case == "unknown commit":
        box.receipts["production"]["fleet_commit"] = "0" * 40
    elif case == "not a commit":
        box.receipts["production"]["fleet_commit"] = "--output=x"
    else:
        opts["read_running"] = False
    plan = make(world, **opts)
    assert not [s for s in plan["steps"] if planmod.BEHIND_WORDS in s["reason"]]
    assert plan["blockers"] == []


def test_a_box_that_runs_the_pin_has_no_catch_up_step(
    world: dict[str, Path], box: FakeBox
) -> None:
    do_up(world)
    # The receipt commit moved the fleet on; the services file did not change.
    (world["fleet"] / "README.md").write_text("notes\n")
    commit_all(world["fleet"], "docs")
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    plan = make(world)
    assert plan["verdict"] == "auto" and plan["steps"]
    assert not any(planmod.BEHIND_WORDS in s["reason"] for s in plan["steps"])


# ── P2-04: WANTED older than PINNED ─────────────────────────────────────────


def _stale_clone(world: dict[str, Path]) -> Path:
    stale = world["app"].parent / "stale"
    git(world["app"].parent, "clone", "-q", str(world["remote"]), str(stale))
    return stale


def _order_steps(plan: dict[str, Any]) -> list[dict[str, Any]]:
    return [s for s in steps_of(plan, "image") if s["container"] is None]


def test_a_stale_checkout_needs_an_approval(world: dict[str, Path], box: FakeBox) -> None:
    do_up(world)
    old = lock_of(world)["envs"]["production"]["commit"]
    stale = _stale_clone(world)
    new = edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    forward = make(world)
    assert forward["verdict"] == "auto" and _order_steps(forward) == []
    do_up(world)

    cx = cx_of(world)
    proj = planmod.load_project(cx, "webapp", cwd=stale)
    one = planmod.make_plan(proj, planmod.PlanOptions())
    whole = planmod.make_env_plan(cx, planmod.PlanOptions(), cwd=stale)
    for plan in (one, whole):
        (step,) = _order_steps(plan)
        assert step["risk"] == "destructive" and step["project"] == "webapp"
        assert step["resource"] == f"{new[:12]} -> {old[:12]}"
        assert "is older than" in step["reason"]
        assert "bay rollback production --project webapp" in step["reason"]
        assert (plan["verdict"], plan["exit_code"]) == ("approve", 10)
        jsonschema.validate(plan, PLAN_SCHEMA)
    with pytest.raises(applymod.Refused, match="no approval"):
        applymod.up(proj, planmod.PlanOptions())
    assert lock_of(world)["envs"]["production"]["commit"] == new


def test_a_commit_of_another_branch_needs_an_approval(
    world: dict[str, Path], box: FakeBox
) -> None:
    do_up(world)
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    do_up(world)
    git(world["app"], "checkout", "-q", "-b", "side", "HEAD~1")
    side = edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "warn"', push=False)
    git(world["app"], "push", "-q", "origin", "side")
    (step,) = _order_steps(make(world, at=side))
    assert step["risk"] == "destructive" and "is on another branch than" in step["reason"]


def test_a_rollback_plan_has_no_order_step(world: dict[str, Path], box: FakeBox) -> None:
    do_up(world)
    first = lock_of(world)["envs"]["production"]["commit"]
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    do_up(world)
    assert _order_steps(make(world, at=first, code_order=False)) == []
    assert applymod.rollback(project(world), planmod.PlanOptions())["result"] == "ok"
    assert lock_of(world)["envs"]["production"]["commit"] == first


def test_an_unknown_order_is_a_note(world: dict[str, Path], box: FakeBox) -> None:
    do_up(world)
    raw = lock_of(world)
    raw["envs"]["production"]["commit"] = "1" * 40
    lockfile.write(lockfile.lock_path(world["fleet"], "webapp"), raw)
    commit_all(world["fleet"], "a pin that no repo holds")
    plan = make(world)
    assert _order_steps(plan) == []
    assert any("Bay cannot tell whether WANTED" in n for n in plan["notes"])


def test_an_in_fleet_project_compares_its_own_commits(
    world: dict[str, Path], box: FakeBox
) -> None:
    path = _in_fleet(world)
    first = git(world["fleet"], "rev-parse", "HEAD")
    applymod.up(planmod.load_project(cx_of(world), "status"), planmod.PlanOptions())
    # Commits that do not touch the project: no order step.
    (world["fleet"] / "README.md").write_text("notes\n")
    commit_all(world["fleet"], "docs")
    path.write_text(path.read_text().replace('MODE = "one"', 'MODE = "two"'))
    commit_all(world["fleet"], "status two")
    status = planmod.load_project(cx_of(world), "status")
    assert _order_steps(planmod.make_plan(status, planmod.PlanOptions())) == []
    applymod.up(status, planmod.PlanOptions())
    status = planmod.load_project(cx_of(world), "status")
    (step,) = _order_steps(planmod.make_plan(status, planmod.PlanOptions(at=first)))
    assert step["risk"] == "destructive"


def test_a_cache_that_cannot_be_fetched_blocks_without_at(
    world: dict[str, Path], box: FakeBox
) -> None:
    do_up(world)
    cx = cx_of(world)
    elsewhere = world["fleet"]
    # The first read makes the cache; then the remote goes away.
    assert planmod.load_project(cx, "webapp", cwd=elsewhere).source == "cache"
    pin = lock_of(world)["envs"]["production"]["commit"]
    world["remote"].rename(world["remote"].with_name("gone.git"))

    result = cli(world, "plan", "--project", "webapp", "--json", "--no-remote", cwd=elsewhere)
    plan = json.loads(result.stdout)
    assert (plan["verdict"], result.exit_code) == ("blocked", 20)
    (blocker,) = plan["blockers"]
    assert "cannot fetch" in blocker and "--at <commit>" in blocker

    proj = planmod.load_project(cx, "webapp", cwd=elsewhere)
    assert proj.fetch_problem
    assert planmod.make_plan(proj, planmod.PlanOptions(at=pin))["blockers"] == []
    whole = planmod.make_env_plan(cx, planmod.PlanOptions(), cwd=elsewhere)
    assert whole["verdict"] == "blocked" and whole["blockers"][0].startswith("webapp: ")
    # The readers still work offline.
    assert applymod.show(proj, remote=False)["envs"]


def test_track_pin_with_newer_code_on_the_box_is_destructive(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _code_deploys(monkeypatch, box)
    old = _build_app(world, track="pin")
    do_up(world)
    _stamp(box, "webapp", old)
    # Forward: the box runs older code than the pin.
    new = _push_code(world, "v2")
    (step,) = [s for s in steps_of(make(world), "image") if s["container"] == "webapp"]
    assert step["risk"] == "safe"
    do_up(world)
    _stamp(box, "webapp", _push_code(world, "v3"))
    # Back: the box runs code that the pinned commit does not hold.
    plan = make(world, at=new)
    (step,) = [s for s in steps_of(plan, "image") if s["container"] == "webapp"]
    assert step["risk"] == "destructive" and "it goes back" in step["reason"]
    assert plan["verdict"] == "approve"
    # An unknown commit on the box: no step can be ordered, so a note says it.
    _stamp(box, "webapp", "2" * 40)
    plan = make(world, at=new)
    (step,) = [s for s in steps_of(plan, "image") if s["container"] == "webapp"]
    assert step["risk"] == "safe"
    assert any("Bay cannot tell whether" in n for n in plan["notes"])
    assert seen


# ── P2-05: a wider exposure and a removed backup ────────────────────────────

SITE = {"image": "ghcr.io/acme/site:1", "domains": ["site.example.com"]}
INTERNAL = {"image": "ghcr.io/acme/site:1"}


def _site(**extra: Any) -> dict[str, Any]:
    return {"services": {"site": {**SITE, **extra}}}


VPN = _site(access="vpn")
PUBLIC = _site(access="public")
ACCESSORY = {"accessories": {"site": INTERNAL}}
PASSWORD = _site(access="public", middleware={"basic_auth": True})
LOCKED = _site(access="public", vpn_routes=["/admin", "/ops"])
LOCKED_LESS = _site(access="public", vpn_routes=["/admin"])
OPENED = _site(access="vpn", public_routes=["/hook"])


def _diff(old: dict[str, Any], new: dict[str, Any]) -> list[dict[str, Any]]:
    return planmod.diff_steps(
        copy.deepcopy(old),
        copy.deepcopy(new),
        project="site",
        mine={"site"},
        resources=set(),
        running={"site"},
    )


@pytest.mark.parametrize(
    ("narrow", "wide", "words"),
    [
        (VPN, PUBLIC, "from tailnet only to public"),
        (VPN, _site(), "from tailnet only to public"),  # no access: the role default is public
        (ACCESSORY, PUBLIC, "from no route to public"),
        (ACCESSORY, VPN, "from no route to tailnet only"),
        (PASSWORD, PUBLIC, "the password is removed"),
        (LOCKED, LOCKED_LESS, "/ops is no longer locked"),
        (LOCKED, PUBLIC, "/admin, /ops is no longer locked"),
        (VPN, OPENED, "/hook opens to the public"),
    ],
)
def test_a_wider_exposure_is_shared_and_a_narrower_one_is_safe(
    narrow: dict[str, Any], wide: dict[str, Any], words: str
) -> None:
    (shared,) = [s for s in _diff(narrow, wide) if s["risk"] == "shared"]
    assert (shared["kind"], shared["container"], shared["project"]) == ("container", "site", "site")
    assert words in shared["reason"]
    back = _diff(wide, narrow)
    assert back and not [s for s in back if s["risk"] == "shared"]


def test_a_new_public_container_is_safe() -> None:
    assert {s["risk"] for s in _diff({}, PUBLIC)} == {"safe"}


def test_a_site_that_becomes_tailnet_only_with_open_paths_is_narrower() -> None:
    assert not [s for s in _diff(PUBLIC, OPENED) if s["risk"] == "shared"]
    # But a path that was locked before is open now.
    opened = _diff(_site(access="public", vpn_routes=["/hook"]), OPENED)
    assert [s for s in opened if s["risk"] == "shared" and "/hook opens" in s["reason"]]


def _volume(**backup: Any) -> dict[str, Any]:
    return {**PUBLIC, "volume_backups": {"site-data": {"container": "site", **backup}}}


def _database(backup: dict[str, Any] | None) -> dict[str, Any]:
    entry = {"image": "postgres:16", **({"backup": backup} if backup is not None else {})}
    return {"accessories": {"site": entry}}


PITR = {"method": "postgres", "pitr": {"enabled": True, "keep_days": 7}}


@pytest.mark.parametrize(
    ("more", "less"),
    [
        (_volume(retain=30), PUBLIC),
        (_volume(retain=30), _volume(retain=7)),
        (_volume(), _volume(retain=7)),  # no retain: the default of 30 days
        (_database({"method": "postgres"}), _database(None)),
        (_database({"method": "postgres", "retain": 14}), _database({"method": "postgres", "retain": 3})),
    ],
)
def test_less_backup_is_shared_and_more_is_safe(more: dict[str, Any], less: dict[str, Any]) -> None:
    down = [s for s in _diff(more, less) if s["kind"] == "backup"]
    assert [s["risk"] for s in down] == ["shared"]
    up = [s for s in _diff(less, more) if s["kind"] == "backup"]
    assert [s["risk"] for s in up] == ["safe"]


def test_a_backup_that_leaves_with_its_container_has_one_destructive_step() -> None:
    steps = _diff(_volume(retain=30), {})
    assert ("container", "destructive") in risks(steps)
    assert ("backup", "shared") not in risks(steps)


def test_fewer_pitr_days_stay_one_step() -> None:
    fewer = copy.deepcopy(PITR)
    fewer["pitr"]["keep_days"] = 3
    down = [s for s in _diff(_database(PITR), _database(fewer)) if s["kind"] == "backup"]
    assert [s["risk"] for s in down] == ["shared"]


def test_a_site_that_goes_public_needs_an_approval(world: dict[str, Path], box: FakeBox) -> None:
    edit_app(world, 'mode = "public"', 'mode = "tailnet"')
    do_up(world)
    edit_app(world, 'mode = "tailnet"', 'mode = "public"')
    plan = make(world)
    assert plan["verdict"] == "approve"
    assert any(s["reason"].startswith("more people can reach webapp") for s in plan["steps"])


# ── P2-06: --plan-id with another env or commit ─────────────────────────────


def test_plan_id_refuses_another_env_and_another_commit(
    world: dict[str, Path], box: FakeBox
) -> None:
    two_box_envs(world)
    old = git(world["app"], "rev-parse", "HEAD")
    new = edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    plan = make(world, env="production")
    planmod.save(cx_of(world), plan)
    pid = plan["plan_id"]

    with pytest.raises(BayError, match="deploys production, not staging"):
        do_up(world, env="staging", plan_id=pid)
    result = cli(world, "up", "staging", "--plan-id", pid, "--project", "webapp")
    assert result.exit_code != 0
    with pytest.raises(BayError, match=f"deploys commit {new[:12]}, and --at {old[:7]} is"):
        do_up(world, at=old[:7], plan_id=pid)
    with pytest.raises(BayError, match="names no commit"):
        do_up(world, at="0" * 12, plan_id=pid)
    assert box.deploys == []

    # No env, and a short name of the same commit: the plan is applied.
    assert do_up(world, at=new[:9], plan_id=pid)["result"] == "ok"
    assert box.deploys == ["production"]


def test_whole_env_plan_id_refuses_another_env(world: dict[str, Path], box: FakeBox) -> None:
    two_box_envs(world)
    plan = make_env(world, env="production")
    planmod.save(cx_of(world), plan)
    pid = plan["plan_id"]
    with pytest.raises(BayError, match="deploys production, not staging"):
        up_env(world, env="staging", plan_id=pid)
    with pytest.raises(BayError, match="--at names the commit of one project"):
        up_env(world, at="0" * 12, plan_id=pid)
    assert box.deploys == []
    assert up_env(world, plan_id=pid)["result"] == "ok"


# ── P2-07: an approval holds for one fleet content ──────────────────────────


def _with_image(world: dict[str, Path], image: str) -> dict[str, Any]:
    path = world["fleet"] / "bay.fleet.toml"
    path.write_text(FLEET_TOML.replace("postgres:16", image))
    return make(world)


def test_an_approval_does_not_cover_other_fleet_content(
    world: dict[str, Path], box: FakeBox
) -> None:
    do_up(world)
    first = _with_image(world, "postgres:16.4")
    assert first["fleet"]["dirty"] is True
    planmod.save(cx_of(world), first)
    # An approval of a dirty fleet is still possible.
    assert cli(world, "approve", first["plan_id"], "--reason", "a patch release").exit_code == 0
    again = _with_image(world, "postgres:16.4")
    assert again["plan_id"] == first["plan_id"] and again["approval"]
    assert again["wanted"]["services_sha256"] == first["wanted"]["services_sha256"]

    other = _with_image(world, "postgres:9")
    # The steps read the same, the content does not.
    def words(plan: dict[str, Any]) -> list[tuple[Any, ...]]:
        return [(s["kind"], s["action"], s["risk"], s["resource"]) for s in plan["steps"]]

    assert words(other) == words(first)
    assert other["plan_id"] != first["plan_id"] and other["approval"] is None


def test_the_content_digest_is_in_both_plans_and_optional_in_the_schema(
    world: dict[str, Path], box: FakeBox
) -> None:
    from bay_cli import compiler

    for plan in (make(world), make_env(world)):
        digest = plan["wanted"]["services_sha256"]
        assert isinstance(digest, str) and len(digest) == 64
        jsonschema.validate(plan, PLAN_SCHEMA)
        del plan["wanted"]["services_sha256"]  # a record of an older Bay
        jsonschema.validate(plan, PLAN_SCHEMA)
    want = make(world)["wanted"]["services_sha256"]
    do_up(world)
    text = (world["fleet"] / "group_vars" / "all" / "services.yml").read_text()
    assert compiler.body_digest(compiler.split_header(text)[1]) == want

    edit_app(world, "port = 3000", 'port = "three"')
    broken = make(world)
    assert broken["wanted"]["services_sha256"] is None
    jsonschema.validate(broken, PLAN_SCHEMA)


# ── P2-08, P2-09 and the region seam: scope.compute ─────────────────────────

BOXES = {
    "boxes": {
        "eu": {"env": "production", "group": "eu"},
        "na": {"env": "production", "group": "na"},
        "ap": {"env": "production", "group": "ap"},
        "lab": {"env": "lab"},
    },
    "tailnet": {"ingress_box": "ap"},
}
HOSTS = {"eu": "192.0.2.21", "na": "192.0.2.22", "ap": "192.0.2.23"}


def _scope(
    steps: list[dict[str, Any]],
    *,
    current: dict[str, Any] | None = None,
    wanted: dict[str, Any] | None = None,
    fleet: dict[str, Any] | None = None,
) -> scopemod.Result:
    return scopemod.compute(
        Context.for_fleet_root(Path("/nonexistent-fleet")),
        fleet or BOXES,
        project="app",
        box="ap",
        box_env="production",
        moves=[],
        steps=steps,
        current=current or {},
        wanted=wanted or {},
        read_map=lambda _cx, _env: ({h: [b] for b, h in HOSTS.items()}, None),
        group_var=lambda _env, _key: None,
    )


CACHE = {"kind": "resource", "resource": "cache", "container": None, "project": None,
         "source": "compile", "action": "update", "risk": "shared"}


def _cache(regions: list[str] | None) -> dict[str, Any]:
    entry: dict[str, Any] = {"image": "redis:7"}
    if regions is not None:
        entry["regions"] = regions
    return {"accessories": {"cache": entry}}


@pytest.mark.parametrize(
    ("old", "new", "boxes"),
    [
        (["eu", "na"], ["eu"], ["ap", "eu", "na"]),
        (["eu"], ["na"], ["ap", "eu", "na"]),
        (["eu"], ["eu", "na"], ["ap", "eu", "na"]),
        (["eu"], ["eu"], ["ap", "eu"]),
    ],
)
def test_a_box_that_a_resource_leaves_is_in_the_scope(
    old: list[str], new: list[str], boxes: list[str]
) -> None:
    res = _scope([CACHE], current=_cache(old), wanted=_cache(new))
    assert res.scope["boxes"] == boxes


@pytest.mark.parametrize(("old", "new"), [(None, ["eu"]), (["eu"], None)])
def test_an_entry_with_no_regions_is_on_every_box(
    old: list[str] | None, new: list[str] | None
) -> None:
    res = _scope([CACHE], current=_cache(old), wanted=_cache(new))
    assert res.scope["all_boxes"] is True


def test_an_own_step_is_placed_by_its_regions() -> None:
    data = {"services": {"app-staging": {"image": "x:1", "regions": ["na"]}, "app": {"image": "x:1"}}}
    own = {"kind": "container", "container": "app-staging", "project": "app", "source": "compile"}
    assert _scope([own], wanted=data).scope["boxes"] == ["ap", "na"]
    # No regions: the box of the project, as before.
    assert _scope([{**own, "container": "app"}], wanted=data).scope["boxes"] == ["ap"]


@pytest.mark.parametrize("kind", ["route", "tailnet_host"])
def test_a_route_step_with_no_ingress_box_deploys_every_box(kind: str) -> None:
    no_ingress = {"boxes": BOXES["boxes"]}
    data = {"services": {"app": {"image": "x:1", "regions": ["ap"]}}}
    step = {"kind": kind, "action": "remove", "container": "app", "source": "compile"}
    res = _scope([step], current=data, fleet=no_ingress)
    assert res.scope["all_boxes"] is True and res.scope["why"] == scopemod.WHY_NO_INGRESS
    assert _scope([step], current=data).scope["boxes"] == ["ap"]


ROUTED_TAILNET = """\
ingress_box = "box-2"
cert_domain = "*.ts.example.com"
allowlist = ["100.64.0.0/10"]

[tailnet.routes.notes]
domain = "notes.ts.example.com"
upstream = "http://laptop.acme.tailnet.internal:8080"
"""


def test_the_last_route_and_the_ingress_box_leave_together(
    world: dict[str, Path], box: FakeBox
) -> None:
    plain = TWO_BOXES + '\n[boxes.box-3]\nenv = "lab"\n'
    doc = world["fleet"] / "bay.fleet.toml"
    doc.write_text(plain.replace('allowlist = ["100.64.0.0/10"]\n', ROUTED_TAILNET))
    commit_all(world["fleet"], "a route on box-2")
    _recompile(world, "compile the route")
    do_up(world)
    assert make(world)["steps"] == []

    doc.write_text(plain)
    commit_all(world["fleet"], "the last route and the ingress box go")
    plan = make(world)
    assert [s["action"] for s in steps_of(plan, "route")] == ["route_removed"]
    # box-2 is not named any more, but it still serves the route.
    assert plan["scope"]["all_boxes"] is True
    assert plan["scope"]["why"] == scopemod.WHY_NO_INGRESS
    assert any("`bay deploy lab`" in n for n in plan["notes"])


def test_the_lost_ingress_note() -> None:
    fleet = {"boxes": BOXES["boxes"]}
    step = {"kind": "route", "action": "remove", "resource": "notes"}
    note = scopemod.lost_ingress_note(fleet, [step], ["production"])
    assert note is not None and "`bay deploy lab`" in note
    assert scopemod.lost_ingress_note(BOXES, [step], ["production"]) is None
    assert scopemod.lost_ingress_note(fleet, [], ["production"]) is None
    assert scopemod.lost_ingress_note(fleet, [step], ["production", "lab"]) is None


def test_the_region_of_a_box_is_its_group_else_its_env() -> None:
    assert scopemod.region_of(BOXES["boxes"], "eu") == "eu"
    assert scopemod.region_of(BOXES["boxes"], "lab") == "lab"
    assert scopemod.region_of(BOXES["boxes"], "gone") is None
    assert scopemod.groups_of(BOXES, ["eu", "lab"]) == {"eu", "lab"}
    assert scopemod.active_on({"regions": ["lab"]}, "lab")
    assert not scopemod.active_on({"regions": ["lab"]}, None)
    assert scopemod.active_on({}, None)


# ── P2-10: the secrets of a sibling env on the same box ─────────────────────


def test_a_sibling_env_that_this_run_creates_needs_its_secrets(
    world: dict[str, Path], box: FakeBox
) -> None:
    path = world["app"] / "bay.toml"
    path.write_text(path.read_text() + STAGING.replace('box = "box-2"\n', ""))
    commit_all(world["app"], "add staging on the same box")
    git(world["app"], "push", "-q", "origin", "main")
    plan = make(world, env="production")
    assert any(s["container"] == "webapp-staging" for s in plan["steps"])
    assert plan["verdict"] == "blocked"
    text = "\n".join(plan["blockers"])
    assert "WEBAPP_STAGING_SESSION_SECRET" in text and SENTINEL not in json.dumps(plan)

    secrets_file(world["fleet"], "production", *ALL_SECRETS)
    commit_all(world["fleet"], "staging secrets")
    assert make(world, env="production")["blockers"] == []


def test_a_missing_secret_of_a_container_with_no_step_does_not_block(
    world: dict[str, Path], box: FakeBox
) -> None:
    status = _in_fleet(world)
    secrets_file(
        world["fleet"], "production", *ALL_SECRETS, "STATUS_TOKEN"
    )
    status.write_text(status.read_text().replace("port = 8080\n", 'port = 8080\nsecrets = ["TOKEN"]\n'))
    commit_all(world["fleet"], "status with a secret")
    applymod.up(planmod.load_project(cx_of(world), "status"), planmod.PlanOptions())
    secrets_file(world["fleet"], "production", *ALL_SECRETS)
    commit_all(world["fleet"], "the secret of status goes")
    plan = make(world)
    assert plan["steps"] and not any(s["project"] == "status" for s in plan["steps"])
    assert plan["blockers"] == []
    # With a step on it, the same gap does block.
    status.write_text(status.read_text().replace('MODE = "one"', 'MODE = "two"'))
    commit_all(world["fleet"], "status changes")
    with pytest.raises(applymod.Refused):
        applymod.up(planmod.load_project(cx_of(world), "status"), planmod.PlanOptions())


# ── P2-11: the boxes of a claim ─────────────────────────────────────────────


def _claim(world: dict[str, Path], **record: Any) -> None:
    path = lockfile.lock_path(world["fleet"], "webapp")
    raw = lockfile.read(path)
    assert raw is not None
    raw["envs"] = {
        "production": {
            "commit": "a" * 40,
            "result": "pending",
            "claimed_by": "machine-z",
            "claimed_at": fleetsync.now_iso(),
            **record,
        }
    }
    path.write_text(json.dumps(raw))


CLAIM_FLEET = """\
name = "testfleet"
default_box = "eu"
default_domain = "example.com"
[boxes.eu]
env = "production"
group = "eu"
[boxes.na]
env = "production"
group = "na"
[boxes.lab]
env = "lab"
"""


def _busy(world: dict[str, Path], env: str, boxes: set[str] | None = None) -> str | None:
    found = planmod.foreign_claim(cx_of(world), {env}, "f" * 12, scoped_boxes=boxes)
    return None if found is None else str(found["box_env"])


def test_a_claim_of_a_move_blocks_both_box_envs(world: dict[str, Path]) -> None:
    (world["fleet"] / "bay.fleet.toml").write_text(CLAIM_FLEET)
    _claim(world, box="lab", claimed_boxes=["eu", "lab"])
    assert _busy(world, "lab") == "lab"
    assert _busy(world, "production") == "production"
    # Per box: a run on the other box of the old env is free, one on the old box is not.
    assert _busy(world, "production", {"eu"}) == "production"
    assert _busy(world, "production", {"na"}) is None


def test_a_claim_with_no_box_list_falls_back_to_its_box(world: dict[str, Path]) -> None:
    (world["fleet"] / "bay.fleet.toml").write_text(CLAIM_FLEET)
    _claim(world, box="lab")
    assert _busy(world, "lab") == "lab" and _busy(world, "production") is None
    # No list at all: every box of the env.
    _claim(world, box="eu")
    assert _busy(world, "production", {"na"}) == "production"
    _claim(world, box="eu", half_boxes=["eu"])
    assert _busy(world, "production", {"na"}) is None
    assert _busy(world, "production", {"eu"}) == "production"


# ── P2-12: an adopted file and an env with no adoption ──────────────────────


def _mapped(tmp_path: Path, doc: dict[str, Any], lock: dict[str, Any] | None) -> set[str]:
    beside = tmp_path / "app"
    beside.mkdir()
    (beside / "site.conf").write_text("conf\n")
    out = planmod._Copy(root=tmp_path / "copy", problems=[], notes=[], labels={})
    planmod._map_files("webapp", doc, beside, lock, out)
    files = tmp_path / "copy" / "files"
    return {p.relative_to(files).as_posix() for p in files.rglob("*") if p.is_file()}


MOUNTED = {"mounts": [{"path": "/etc/site.conf", "from": "site.conf"}]}


def _adopted(target: str) -> dict[str, Any]:
    return {"adopted": {"files": {"site.conf": target}}}


@pytest.mark.parametrize(
    ("deploy", "envs", "targets"),
    [
        (["production", "staging"], {"production": "old/site.conf"},
         {"old/site.conf", "webapp/site.conf"}),
        (["production"], {"production": "old/site.conf"}, {"old/site.conf"}),
        (["production", "staging"], {"production": "a.conf", "staging": "b.conf"},
         {"a.conf", "b.conf"}),
        # An env that left the bay.toml keeps its file until it is removed.
        (["production"], {"staging": "old/site.conf"}, {"old/site.conf", "webapp/site.conf"}),
        (["production"], {}, {"webapp/site.conf"}),
        ([], {}, {"webapp/site.conf"}),
    ],
)
def test_every_env_gets_its_mounted_file(
    tmp_path: Path, deploy: list[str], envs: dict[str, str], targets: set[str]
) -> None:
    doc = {**MOUNTED, "deploy": {e: {} for e in deploy}}
    lock = {"envs": {e: _adopted(t) for e, t in envs.items()}} if envs else None
    assert _mapped(tmp_path, doc, lock) == targets


# ── P2-13: --force-code for the whole environment ───────────────────────────


def _unknown_code(world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch) -> None:
    _code_deploys(monkeypatch, box)
    _build_app(world)
    do_up(world)
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    _stamp(box, "webapp", "3" * 40)  # code that no repo holds


def test_force_code_reaches_a_whole_env_plan(
    world: dict[str, Path], box: FakeBox, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unknown_code(world, box, monkeypatch)
    blocked = cli(world, "plan", "production", "--json", cwd=world["fleet"])
    assert blocked.exit_code == 20, blocked.output
    assert any("--force-code" in b for b in json.loads(blocked.stdout)["blockers"])

    result = cli(world, "plan", "production", "--force-code", "--json", cwd=world["fleet"])
    plan = json.loads(result.stdout)
    assert (plan["verdict"], result.exit_code) == ("approve", 10)
    assert planmod.saved_force_code(plan) is True
    # The saved plan carries the flag: not stale, with no flag typed again.
    ok = cli(world, "approve", plan["plan_id"], "--reason", "the box is wrong", cwd=world["fleet"])
    assert ok.exit_code == 0, ok.output
    done = cli(world, "up", "production", "--plan-id", plan["plan_id"], "--json", cwd=world["fleet"])
    assert done.exit_code == 0, done.output
    assert box.deploys == ["production", "production"]


def test_an_order_step_is_not_read_as_force_code(world: dict[str, Path], box: FakeBox) -> None:
    do_up(world)
    stale = _stale_clone(world)
    edit_app(world, 'LOG_LEVEL = "info"', 'LOG_LEVEL = "debug"')
    do_up(world)
    proj = planmod.load_project(cx_of(world), "webapp", cwd=stale)
    plan = planmod.make_plan(proj, planmod.PlanOptions())
    assert ("image", "destructive") in risks(plan["steps"])
    assert planmod.saved_force_code(plan) is False


def test_all_boxes_with_no_project_says_it_changes_nothing(
    world: dict[str, Path], box: FakeBox
) -> None:
    from bay_cli.commands.project_cmd import ALL_BOXES_NOTE

    result = cli(world, "plan", "production", "--all-boxes", "--json", cwd=world["fleet"])
    assert ALL_BOXES_NOTE in json.loads(result.stdout)["notes"]
    result = cli(world, "plan", "production", "--json", cwd=world["fleet"])
    assert ALL_BOXES_NOTE not in json.loads(result.stdout)["notes"]
    done = cli(world, "up", "production", "--all-boxes", "--json", cwd=world["fleet"])
    assert done.exit_code == 0, done.output
    assert ALL_BOXES_NOTE in json.loads(done.stdout)["notes"]


# ── P2-14: group_vars in Ansible's order ────────────────────────────────────

BOX = {"env": "production", "group": "one"}


def _ansible(fleet: Path, *keys: str) -> dict[str, Any]:
    """What the real Ansible gives the host of box-1."""
    tool = Path(sys.executable).with_name("ansible-inventory")
    if not tool.is_file():
        found = shutil.which("ansible-inventory")
        if found is None:
            pytest.skip("ansible-inventory is not installed")
        tool = Path(found)
    config = fleet / "empty.cfg"  # never the config of this machine
    config.write_text("[defaults]\n")
    proc = subprocess.run(
        [str(tool), "-i", "hosts/production", "--playbook-dir", ".", "--list"],
        cwd=fleet,
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "ANSIBLE_CONFIG": str(config)},
    )
    listed = json.loads(proc.stdout)
    assert listed["one"]["hosts"] == ["192.0.2.11"]
    # Ansible leaves a host with no variable out of hostvars.
    found_vars = listed["_meta"]["hostvars"].get("192.0.2.11", {})
    return {k: found_vars.get(k) for k in keys}


@pytest.fixture
def vars_fleet(tmp_path: Path) -> Path:
    fleet = tmp_path / "vars-fleet"
    (fleet / "hosts").mkdir(parents=True)
    (fleet / "hosts" / "production").write_text("[production:children]\none\n\n[one]\n192.0.2.11\n")
    return fleet


def _write(fleet: Path, files: dict[str, dict[str, Any]]) -> None:
    for rel, data in files.items():
        path = fleet / "group_vars" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(data))


GROUP_VARS_CASES = {
    "a folder hides the flat file": {
        "production.yml": {"stack_name": "flat", "backup_enabled": False, "only_flat": "x"},
        "production/main.yml": {"stack_name": "folder", "backup_enabled": True},
    },
    "the last file of a folder wins": {
        "production/a.yml": {"stack_name": "first", "backup_enabled": False},
        "production/z.yml": {"stack_name": "last", "backup_enabled": True},
    },
    "yml and yaml sort together": {
        "production/b.yaml": {"stack_name": "last", "backup_enabled": True},
        "production/a.yml": {"stack_name": "first", "backup_enabled": False},
    },
    "a flat file alone": {"production.yml": {"stack_name": "flat", "backup_enabled": True}},
    "the box group before the env, and the env before all": {
        "all/main.yml": {"stack_name": "all", "backup_enabled": False},
        "production/main.yml": {"stack_name": "env", "backup_enabled": False},
        "one/main.yml": {"backup_enabled": True},
    },
}


@pytest.mark.parametrize("case", sorted(GROUP_VARS_CASES))
def test_group_vars_are_read_as_ansible_reads_them(vars_fleet: Path, case: str) -> None:
    _write(vars_fleet, GROUP_VARS_CASES[case])
    want = _ansible(vars_fleet, "stack_name", "backup_enabled", "only_flat")
    cx = Context.for_fleet_root(vars_fleet)
    for key, value in want.items():
        assert boxvars.box_var(vars_fleet, "box-1", BOX, key)[1] == value, key
    assert boxvars.box_flag(vars_fleet, "box-1", BOX, "backup_enabled")[0] is want["backup_enabled"]
    assert planmod.stack_name(cx, "production") == want["stack_name"]
    assert planmod._group_var(cx, "production", "stack_name") == want["stack_name"]


def test_an_empty_folder_hides_the_flat_file(vars_fleet: Path) -> None:
    _write(vars_fleet, {"production.yml": {"stack_name": "flat"}})
    (vars_fleet / "group_vars" / "production").mkdir()
    assert _ansible(vars_fleet, "stack_name") == {"stack_name": None}
    cx = Context.for_fleet_root(vars_fleet)
    assert planmod._group_var(cx, "production", "stack_name") is None
    assert planmod.stack_name(cx, "production") == "bay"
    # The scratch copy of a plan keeps that folder.
    scratch = vars_fleet.parent / "scratch"
    planmod._copy_box_group_vars(vars_fleet, scratch)
    assert (scratch / "group_vars" / "production").is_dir()


def test_vault_and_secrets_files_are_skipped(vars_fleet: Path) -> None:
    _write(vars_fleet, {"production/main.yml": {"stack_name": "plain"}})
    folder = vars_fleet / "group_vars" / "production"
    (folder / "z-vault.yml").write_text("$ANSIBLE_VAULT;1.1;AES256\n6162\n")
    (folder / "zz-broken.yml").write_text("a: [\n")
    (folder / "secrets.yml").write_text("stack_name: from-the-secrets-file\n")
    cx = Context.for_fleet_root(vars_fleet)
    assert planmod.stack_name(cx, "production") == "plain"


def test_services_at_reads_only_a_file_bay_wrote(world: dict[str, Path], box: FakeBox) -> None:
    cx = cx_of(world)
    head = gitrepo.head(world["fleet"])
    assert head is not None
    data = planmod.services_at(cx, head)
    assert data is not None and "postgres" in data["accessories"]
    (world["fleet"] / "group_vars" / "all" / "services.yml").write_text("services: {}\n")
    assert planmod.services_at(cx, commit_all(world["fleet"], "by hand")) is None
    assert planmod.services_at(cx, "HEAD") is None
