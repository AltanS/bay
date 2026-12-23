"""``bay plan``: WANTED against PINNED and RUNNING, steps with a risk, one verdict.

The three truths:

WANTED
    ``bay.toml`` at the project's current commit (``git show <commit>:bay.toml``
    in the checkout you stand in, else in the fleet's repo cache, see
    :mod:`bay_cli.reposource`). Uncommitted edits are not part of it.
PINNED
    ``projects/<name>/bay.lock`` in the fleet, and the services file the fleet
    last compiled from it.
RUNNING
    The box receipt (``docs/deploy-receipt.md``), only the part that names
    this project's containers.

"The fleet decides. Main suggests. The box reports."

How a plan is made:

1. Copy the fleet inputs to a temp dir. Every project with a pinned commit
   is read at that commit, the planned project at the WANTED commit. A
   project whose lock pins no commit yet (just after ``bay init``) is left
   out: nothing of it is deployed. A project with no repo lives in the fleet
   (``projects/<name>/``); it is read from the fleet repo at its pin, or at
   the fleet's HEAD when it has none. The files a bay.toml mounts are mapped
   to ``files/<target>`` in the copy. ``bay compile`` uses the same copy.
2. Compile that copy, so the whole fleet is compiled as ``bay up`` would.
3. Diff the result against the services file in the fleet, entry by entry.
   Each difference becomes one or more steps; the risk of a step is set by
   the data it touches (the risk table is in ``docs/plan.md``).
4. Read the box receipt (skip with ``--no-remote``).
5. Only with ``--remote``: run today's deploy in check mode with the plan-only
   switch against the compiled file. Each box renders the env files it would
   write into a scratch directory (never the live ones), hashes those, and
   hands back its prediction (one entry per container: action and reasons,
   ``env_file`` when the env file bytes would change). A predicted change the
   diff does not explain becomes a step with ``source: box``
   (:func:`box_steps`). Without it, the steps come from the diff alone and
   ``box_checked`` is false.

The plan JSON is ``schemas/plan.schema.json``. A plan is saved to
``<fleet>/plans/<plan_id>.json``. ``plan_id`` is the first 12 hex digits of
the SHA-256 of the plan body: the same inputs give the same id, so
``bay approve <id>`` followed by ``bay up`` finds the approval again.

No secret value is ever read into a plan: secrets are compared by name
(:mod:`bay_cli.secrets_check`), and compiled entries only hold
``{{ secrets.NAME }}`` references, which the plan never copies.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import shutil
import tempfile
import tomllib
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

from bay_cli import boxvars, gitrepo, layout, lockfile, reposource
from bay_cli import scope as scopemod
from bay_cli.context import Context
from bay_cli.errors import BayError, ErrorCode
from bay_cli.fleet import (
    FILES_DIR,
    FLEET_FILE,
    FLEET_PREFIX,
    GENERATED_SERVICES,
    LOCK_FILE,
    LOCK_SUFFIX,
    PROJECTS_DIR,
    LockTooNew,
    lock_version_message,
)
from bay_cli.utils.atomic import atomic_write_text

PLAN_VERSION = 1
PLANS_DIR = "plans"
APPROVED_SUFFIX = ".approved"

VERDICT_EXIT = {"auto": 0, "approve": 10, "blocked": 20, "stale": 30}

UNPLANNED_NOTE = (
    "bay up also refreshes the shared proxy, the gateway and the update watcher on the "
    "boxes of {box_env}. Those changes come from the fleet, not from bay.toml, and are "
    "not listed as steps."
)

#: ``(cx, box_env) -> [{"env", "box", "receipt", "error"}]``, as receipts.fetch_receipts.
ReceiptReader = Callable[[Context, str], list[dict[str, Any]]]
#: ``(cx, box_env, compiled_services_file) -> [{"box", "report", "error"}]``,
#: one entry per box of the env; ``report`` is the plan-only JSON the box
#: printed (``python -m bay_reconcile --plan-only``). Raises on failure.
BoxCheck = Callable[[Context, str, Path], list[dict[str, Any]] | None]


# ── Project ─────────────────────────────────────────────────────────────────


@dataclass
class ProjectRef:
    """One project of one fleet, as plan, up and show see it."""

    cx: Context
    name: str
    fleet: dict[str, Any]
    lock_file: Path
    lock: dict[str, Any]
    #: The git repo WANTED is read from: the fleet root for a project in the
    #: fleet, else the checkout you stand in or the fleet's repo cache.
    checkout: Path
    toml_path: str
    #: True for a project whose bay.toml is projects/<name>/bay.toml in the
    #: fleet; ``checkout`` is then the fleet root.
    in_fleet: bool = False
    #: ``fleet``, ``checkout`` or ``cache``: where ``checkout`` came from.
    source: str = "fleet"
    #: The directory the command ran in, when it was given (a matching
    #: checkout there is read before the cache).
    cwd: Path | None = None
    #: Lines for the reader: a lock move, a cache that could not be fetched.
    notes: list[str] = field(default_factory=list)
    #: Why the repo cache could not be fetched, when WANTED is read from it. A plan
    #: with no ``--at`` is then blocked (:func:`stale_cache_blocker`).
    fetch_problem: str | None = None
    #: The repo cache for :func:`_order_repos`, fetched once per project read.
    order_cache: list[Path] | None = field(default=None, repr=False, compare=False)

    @property
    def primary_env(self) -> str:
        return str(self.fleet.get("primary_env", "production"))

    @property
    def repo(self) -> str | None:
        repo = self.lock.get("repo")
        return str(repo) if repo else None

    @property
    def scope(self) -> str:
        """The fleet folder of the project: ``projects/<name>``."""
        return f"{PROJECTS_DIR}/{self.name}"

    @property
    def scope_spec(self) -> list[str]:
        """Pathspecs whose last commit is an in-fleet project's commit.

        The folder minus its ``bay.lock``: ``bay up`` commits the lock, and
        that commit must not change the project's WANTED commit.
        """
        return scope_spec(self.name)


def scope_spec(name: str) -> list[str]:
    folder = f"{PROJECTS_DIR}/{name}"
    return [folder, f":(exclude){folder}/{LOCK_FILE}"]


def load_fleet_doc(cx: Context) -> dict[str, Any]:
    from bay_cli.fleet import FleetError, load_fleet_file

    try:
        return load_fleet_file(cx.fleet_root)
    except FleetError as exc:
        raise BayError(
            "the fleet file is not valid:\n  " + "\n  ".join(exc.lines),
            code=ErrorCode.CONFIG_ERROR,
        ) from None


def load_project(
    cx: Context,
    name: str,
    *,
    expect_fleet: str | None = None,
    cwd: Path | None = None,
    fetch: bool = True,
) -> ProjectRef:
    """The project ``name`` of the fleet at ``cx``.

    A project with ``projects/<name>/bay.toml`` lives in the fleet. Any other
    project is read from its ``repo``: the checkout at ``cwd`` when its
    origin is that repo, else the fleet's repo cache (cloned when missing,
    fetched first with ``fetch``). A flat lock of a format 1 fleet
    (``projects/<name>.lock``) is read where it is: only a writing verb moves
    it (:func:`bay_cli.layout.ensure_for_write`), before it loads the project.
    """
    layout.note_pending(cx.fleet_root)
    fleet_doc = load_fleet_doc(cx)
    if expect_fleet is not None and fleet_doc.get("name") != expect_fleet:
        raise BayError(
            f"bay.toml names fleet {expect_fleet}, but {cx.fleet_root} is fleet "
            f"{fleet_doc.get('name')}",
            hint="Pass --fleet with the right fleet directory.",
        )
    lock_file = lockfile.lock_path(cx.fleet_root, name)
    lock_rel = f"{PROJECTS_DIR}/{name}/{LOCK_FILE}"
    flat = cx.fleet_root / PROJECTS_DIR / f"{name}{LOCK_SUFFIX}"
    if not lock_file.exists() and flat.is_file():
        lock_file, lock_rel = flat, f"{PROJECTS_DIR}/{flat.name}"
    try:
        raw = lockfile.read(lock_file)
    except LockTooNew as exc:
        raise BayError(lock_version_message(lock_rel, exc.found)) from None
    except ValueError as exc:
        raise BayError(f"{lock_rel} is not valid JSON: {exc}") from None
    in_dir = cx.fleet_root / PROJECTS_DIR / name / "bay.toml"
    if raw is None:
        if not in_dir.is_file():
            raise BayError(
                f"project {name} is not in fleet {fleet_doc.get('name')}",
                code=ErrorCode.NOT_FOUND,
                hint="Run `bay init` in the app repo first.",
            )
        raw = lockfile.new_lock(name, repo=None)
    base = {
        "cx": cx,
        "name": name,
        "fleet": fleet_doc,
        "lock_file": lock_file,
        "lock": raw,
        "cwd": cwd,
        "notes": [],
    }
    if in_dir.is_file():
        return ProjectRef(
            **base,
            checkout=cx.fleet_root,
            toml_path=f"{PROJECTS_DIR}/{name}/bay.toml",
            in_fleet=True,
            source="fleet",
        )
    repo = raw.get("repo")
    if not repo:
        raise BayError(
            f"{lock_rel} names no repo, and there is no {PROJECTS_DIR}/{name}/bay.toml "
            "in the fleet",
            hint="Set repo in the lock (bay init does), or move the bay.toml into the fleet.",
        )
    toml_path = str(raw.get("toml_path", "bay.toml"))
    checkout = reposource.checkout_for(cwd, str(repo))
    if checkout is not None:
        return ProjectRef(**base, checkout=checkout, toml_path=toml_path, source="checkout")
    cache, problem = reposource.ensure_cache(cx.fleet_root, str(repo), fetch=fetch)
    if cache is None:
        raise BayError(
            f"project {name}: {problem}",
            hint="Check the repo URL in the lock and your access to it, or run the "
            "command inside a checkout of the repo.",
        )
    ref = ProjectRef(**base, checkout=cache, toml_path=toml_path, source="cache")
    if problem:
        ref.fetch_problem = problem
        ref.notes.append(f"{problem}; the plan reads what the cache already holds")
    return ref


def stale_cache_blocker(proj: ProjectRef, at: str | None) -> str | None:
    """A blocker when WANTED comes from a repo cache that could not be fetched.

    The cache can be old, and then ``bay up`` moves the project back to an old
    commit. ``--at`` names the commit, so nothing is guessed: no blocker. The
    readers (``bay show``) only get the note of :func:`load_project`.
    """
    if proj.fetch_problem is None or at is not None:
        return None
    return (
        f"{proj.fetch_problem}; the cache can be old, so the newest commit of {proj.name} is "
        "not known. Restore the access to the repo, pass --at <commit>, or run the command "
        "inside a checkout of the repo"
    )


def project_containers(
    name: str, doc: Mapping[str, Any], lock_raw: Mapping[str, Any], primary_env: str
) -> dict[str, dict[str, str]]:
    """``{env: {service: container name}}`` for a project.

    Mirrors ``compiler._Compiler._container_name``: the lockfile's adopted
    name wins, else ``<name>`` / ``<name>-<env>`` plus ``-<service>``.
    """
    out: dict[str, dict[str, str]] = {}
    services = doc.get("services") or {}
    for env in doc.get("deploy") or {}:
        adopted = (lock_raw.get("envs") or {}).get(env, {}).get("adopted", {}).get("containers", {})
        base = name if env == primary_env else f"{name}-{env}"
        names: dict[str, str] = {}
        for service in ["web", *sorted(services)]:
            names[service] = adopted.get(service) or (
                base if service == "web" else f"{base}-{service}"
            )
        out[str(env)] = names
    return out


def resolve_box(
    proj: ProjectRef, env: str, doc: Mapping[str, Any] | None
) -> tuple[str | None, str | None]:
    """``(box, box_env)``: the lock's box wins, then bay.toml, then the fleet default.

    ``box_env`` is the box's ``env`` in bay.fleet.toml: the group a deploy targets.
    The compiler uses the same order, so an edit of ``deploy.<env>.box`` never
    moves a workload by itself: the plan shows it as a ``move`` step
    (:func:`move_record`) and ``bay up`` writes the new box into the lock.
    """
    record = (proj.lock.get("envs") or {}).get(env, {})
    deploy = ((doc or {}).get("deploy") or {}).get(env, {})
    box = record.get("box") or deploy.get("box") or proj.fleet.get("default_box")
    return box_and_env(proj.fleet, box)


def box_and_env(fleet: Mapping[str, Any], box: Any) -> tuple[str | None, str | None]:
    """``(box, box_env)``; ``box_env`` is None when the fleet has no such box."""
    boxes = fleet.get("boxes") or {}
    if not box or box not in boxes:
        return (str(box) if box else None), None
    return str(box), str(boxes[box]["env"])


def half_next(project: str, env: str, half: Sequence[str], box: str | None) -> str:
    """The ``bay up`` that covers every box a HALF record waits for (2.18.1).

    A one-project run always deploys the project's own box. Any other box needs
    ``--all-boxes``: the next plan may not take it into its scope.
    """
    flag = "" if set(half) <= {box} else " --all-boxes"
    return f"bay up {env} --project {project}{flag}"


def half_plan_note(
    proj: ProjectRef, env: str, box: str | None, box_env: str | None, scope: Mapping[str, Any]
) -> str | None:
    """The note of a one-project plan whose scope skips a box the project waits for."""
    if box_env is None:
        return None
    record = (proj.lock.get("envs") or {}).get(env) or {}
    env_set = scopemod.env_boxes(proj.fleet.get("boxes") or {}, box_env)
    half = [b for b in lockfile.half_boxes(record, env_set) if not env_set or b in env_set]
    skipped = [b for b in half if b not in (scope.get("boxes") or [])]
    if not skipped:
        return None
    return (
        f"{proj.name} {env} is HALF: an earlier bay up failed or never reported on box "
        f"{', '.join(skipped)}, and this plan skips it. The project stays HALF after this "
        f"run. Run {half_next(proj.name, env, half, box)}"
    )


def wanted_box(fleet: Mapping[str, Any], doc: Mapping[str, Any] | None, env: str) -> str | None:
    """WANTED box: ``deploy.<env>.box`` in bay.toml, else the fleet's default box."""
    deploy = ((doc or {}).get("deploy") or {}).get(env) or {}
    box = deploy.get("box") or fleet.get("default_box")
    return str(box) if box else None


def pinned_box(lock: Mapping[str, Any], env: str) -> str | None:
    """PINNED box: the box the lock records for ``env``, or None before the first ``bay up``."""
    box = ((lock.get("envs") or {}).get(env) or {}).get("box")
    return str(box) if box else None


# ── Reading WANTED ──────────────────────────────────────────────────────────


@dataclass
class Wanted:
    commit: str | None
    toml: bytes | None
    doc: dict[str, Any] | None
    dirty: bool | None
    problems: list[str] = field(default_factory=list)

    @property
    def toml_sha256(self) -> str | None:
        return hashlib.sha256(self.toml).hexdigest() if self.toml is not None else None


def deploy_branch(proj: ProjectRef, env: str | None) -> str | None:
    """The branch ``[deploy.<env>].branch`` declares for a mirror-cache project, or None.

    Read from the pinned ``bay.toml`` (the branch the box's webhook follows),
    else from the mirror's HEAD. With no ``env`` the branch counts only when
    every environment declares the same one.
    """
    docs = [doc_at(proj, proj.lock.get("commit")), doc_at(proj, "HEAD")]
    for doc in docs:
        if not isinstance(doc, Mapping):
            continue
        deploy = doc.get("deploy") or {}
        if not isinstance(deploy, Mapping):
            continue
        if env is not None:
            table = deploy.get(env)
            branch = table.get("branch") if isinstance(table, Mapping) else None
            if branch:
                return str(branch)
            continue
        branches = {
            str(v.get("branch")) for v in deploy.values() if isinstance(v, Mapping)
        }
        if len(branches) == 1 and "None" not in branches:
            return branches.pop()
    return None


def read_wanted(proj: ProjectRef, at: str | None, env: str | None = None) -> Wanted:
    """WANTED for ``proj``: the commit at ``at``, else HEAD of its checkout.

    A mirror cache (``source == "cache"``) has no work tree, and its HEAD is
    the remote's default branch. So there WANTED is ``refs/heads/<branch>``
    of ``[deploy.<env>].branch`` (:func:`deploy_branch`); HEAD only when the
    project declares no branch.
    """
    checkout = proj.checkout
    if not gitrepo.is_repo(checkout):
        return Wanted(None, None, None, None, [f"the checkout {checkout} is not a git repo"])
    if proj.in_fleet:
        dirty = gitrepo.path_dirty(checkout, proj.scope_spec)
    elif proj.source == "cache":
        dirty = None  # a mirror has no work tree
    else:
        dirty = gitrepo.dirty(checkout)
    ref = at or "HEAD"
    if at is None and proj.source == "cache" and not proj.in_fleet:
        branch = deploy_branch(proj, env)
        if branch:
            ref = f"refs/heads/{branch}"
    commit = gitrepo.resolve_commit(checkout, ref)
    if commit is None:
        what = f"commit {at}" if at else ("HEAD" if ref == "HEAD" else f"branch {ref[11:]}")
        return Wanted(None, None, None, dirty, [f"{what} is not reachable in {checkout}"])
    if proj.in_fleet:
        # WANTED is the fleet's committed file; its commit is the last one that
        # touched projects/<name>/ (the bay.toml or a file it mounts), never
        # counting projects/<name>/bay.lock, which bay up commits itself.
        changed = gitrepo.last_change(checkout, proj.scope_spec, commit)
        if changed is None:
            return Wanted(
                None,
                None,
                None,
                dirty,
                [f"{proj.scope} is not committed in the fleet; commit it first"],
            )
        commit = changed
    data = gitrepo.show_file(checkout, commit, proj.toml_path)
    if data is None:
        return Wanted(
            commit,
            None,
            None,
            dirty,
            [f"{proj.toml_path} is not committed at {commit[:12]}; commit it first"],
        )
    try:
        doc = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        return Wanted(commit, data, None, dirty, [f"{proj.toml_path} at {commit[:12]}: {exc}"])
    return Wanted(commit, data, doc, dirty)


def doc_at(proj: ProjectRef, commit: str | None) -> dict[str, Any] | None:
    if not commit:
        return None
    repo, full = proj.checkout, gitrepo.resolve_commit(proj.checkout, commit)
    if full is None and not proj.in_fleet and proj.repo:
        found = reposource.find_commit(proj.cx.fleet_root, proj.repo, commit, cwd=proj.cwd)
        repo, full = found.path or repo, found.commit
    data = gitrepo.show_file(repo, full, proj.toml_path) if full else None
    if data is None:
        return None
    try:
        return tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None


def adopt_pending(proj: ProjectRef, env: str, commit: str | None) -> bool:
    """True when ``commit`` is the app commit ``bay adopt`` made for ``proj`` (docs/plan.md).

    ``bay up`` takes it before it is pushed, and moves no code for it.
    """
    from bay_cli.adopt import is_adopt_commit

    return not proj.in_fleet and is_adopt_commit(proj.lock, env, commit)


def _unpushed_note(proj: ProjectRef, commit: str, adopt_commit: bool) -> str:
    if adopt_commit:
        return (
            f"commit {commit[:12]} is the bay adopt commit and not pushed yet; bay up takes "
            "it and moves no code, then run git push"
        )
    return f"commit {commit[:12]} is not on a branch of {proj.repo}; bay up refuses it: push first"


def commit_on_remote(proj: ProjectRef, commit: str) -> bool | None:
    """Is ``commit`` of a repo project on a branch of its remote? True for a fleet project.

    Read in the checkout (its remote-tracking branches) and in the fleet's
    repo cache (fetched before the plan). None when neither can tell.
    """
    if proj.in_fleet or not proj.repo:
        return True
    answers: list[bool | None] = []
    if proj.source == "checkout":
        answer = gitrepo.on_remote(proj.checkout, commit)
        if answer:
            return True
        answers.append(answer)
    # The cache was fetched when the project was loaded from it; a checkout
    # may know an older remote, so the cache is fetched then.
    cache, problem = reposource.ensure_cache(
        proj.cx.fleet_root, proj.repo, fetch=proj.source != "cache"
    )
    if cache is not None and gitrepo.resolve_commit(cache, commit) is not None:
        answers.append(gitrepo.on_remote(cache, commit))
    elif cache is not None and problem is None:
        answers.append(False)
    if any(a is True for a in answers):
        return True
    if any(a is False for a in answers):
        return False
    return None


# ── Compiling a copy of the fleet ───────────────────────────────────────────


@dataclass
class Compiled:
    result: Any  # compiler.CompileResult | None
    errors: list[str]
    workdir: Path
    notes: list[str] = field(default_factory=list)
    #: ``{project: commit}`` for every project the compile read: a repo
    #: project's pinned commit, or for a project in the fleet the last fleet
    #: commit that touched ``projects/<name>/`` at or before the commit read
    #: (the same form as its WANTED commit). ``bay up`` pins these.
    commits: dict[str, str] = field(default_factory=dict)
    #: Repo projects left out because their lock pins no commit yet.
    unpinned: list[str] = field(default_factory=list)
    #: Uncommitted fleet files that are not deployed (see :func:`uncommitted_notes`).
    uncommitted: list[str] = field(default_factory=list)
    #: ``{container: project}`` for every container a project of the compile owns.
    owners: dict[str, str] = field(default_factory=dict)

    @property
    def files_root(self) -> Path:
        """``files/`` of the scratch fleet: what the deploy copies config files from.

        The fleet's ``files/`` at its commit plus every file a bay.toml mounts
        from beside it (:func:`_map_files`). Passed to the deploy as
        ``bay_config_files_root``. It lives as long as this compile.
        """
        path = self.workdir / "fleet" / FILES_DIR
        path.mkdir(parents=True, exist_ok=True)
        return path

    def services_file(self) -> Path | None:
        if self.result is None:
            return None
        path = self.workdir / "compiled-services.yml"
        if not path.exists():
            path.write_text(self.result.text())
        return path


@dataclass
class CompiledCache:
    """Keep the scratch fleet and host maps from planning alive for ``bay up``."""

    stack: ExitStack
    compiled: Compiled | None = None
    pins: dict[str, str] = field(default_factory=dict)
    boxes: dict[str, dict[str, str]] = field(default_factory=dict)
    host_maps: dict[str, dict[str, list[str]]] = field(default_factory=dict)


def _mount_sources(doc: Mapping[str, Any]) -> list[str]:
    """Every ``from`` of the file's mounts, without the ``fleet:`` ones."""
    levels = [doc, *(v for v in (doc.get("services") or {}).values() if isinstance(v, dict))]
    out: list[str] = []
    for level in levels:
        for mount in level.get("mounts") or []:
            if isinstance(mount, dict) and isinstance(mount.get("from"), str):
                src = mount["from"].rstrip("/")
                if not src.startswith(FLEET_PREFIX):
                    out.append(src)
    return list(dict.fromkeys(out))


def _join(directory: str, rel: str) -> str:
    return rel if directory in ("", ".") else f"{directory}/{rel}"


@dataclass
class _Copy:
    root: Path
    problems: list[str]
    notes: list[str]
    labels: dict[str, str]
    commits: dict[str, str] = field(default_factory=dict)
    unpinned: list[str] = field(default_factory=list)
    #: Repo project -> the directory its files were extracted into.
    checkouts: dict[str, Path] = field(default_factory=dict)


def _materialize(
    cx: Context, tmp: Path, pins: Mapping[str, str], *, cwd: Path | None = None
) -> _Copy:
    """Copy the fleet inputs to ``tmp/fleet`` with every project read at its pin.

    * A repo project (no ``projects/<name>/bay.toml``) is read at its lock
      ``commit`` (or its pin in ``pins``) from the checkout at ``cwd`` when
      its origin is the lock's repo, else from the fleet's repo cache
      (:mod:`bay_cli.reposource`). Its bay.toml and the files it mounts land
      in ``tmp/checkouts/<name>``. With no commit yet it is left out, with a
      note. A commit found in neither place is a problem, never a skip.
    * A project in the fleet (``projects/<name>/``) is read from the fleet
      repo at its lock ``commit``; with no lock or no commit, at the fleet's
      HEAD, with a note. The working tree is never read. Its lock is the one
      in the working tree (the pin, not the pinned commit's copy).
    * The fleet's ``files/`` tree (rig files, resource files, shared files)
      is read at the fleet's HEAD.
    * Every file a project mounts from beside its bay.toml is copied to
      ``files/<target>`` in the copy, where ``<target>`` is the adopted path
      from the lock or ``<name>/<from>``: the place the deploy reads. For a
      project in the fleet the file is the fleet HEAD's, then the pin's (a file
      moved beside the toml after the pin is found); else ``files/<target>`` at HEAD.

    Every path the compiler and ``fleet.load_inputs`` read from the fleet root
    is copied here: ``bay.fleet.toml``, ``group_vars/all/*.y*ml``, the plain
    (not vault) ``group_vars`` of the other groups (``bay_cli.boxvars`` reads a
    box's flags there), ``projects/`` (``bay.toml``, its files and
    ``bay.lock``) and ``files/``.
    """
    root = tmp / "fleet"
    root.mkdir(parents=True)
    out = _Copy(root=root, problems=[], notes=[], labels={})
    src = cx.fleet_root
    if (src / FLEET_FILE).is_file():
        shutil.copy2(src / FLEET_FILE, root / FLEET_FILE)
    projects_src = src / PROJECTS_DIR
    projects_dst = root / PROJECTS_DIR
    projects_dst.mkdir()
    all_src = cx.env_dir("all")
    all_dst = root / "group_vars" / "all"
    all_dst.mkdir(parents=True)
    generated = (src / GENERATED_SERVICES).resolve()
    for path in (
        sorted([*all_src.glob("*.yml"), *all_src.glob("*.yaml")]) if all_src.is_dir() else []
    ):
        if path.resolve() == generated or path.name.startswith(("secrets", "vault")):
            continue
        shutil.copy2(path, all_dst / path.name)
    _copy_box_group_vars(src, root)

    locks: dict[str, dict[str, Any]] = {}
    for stem, lock in lock_files(src):
        try:
            raw = lockfile.read(lock)
        except (OSError, ValueError) as exc:
            out.problems.append(f"{lock.relative_to(src)}: {exc}")
            continue
        if raw is not None:
            locks[stem] = raw

    fleet_head = gitrepo.head(src)
    _copy_files_tree(src, fleet_head, out)
    in_fleet: set[str] = set()
    for child in sorted(projects_src.iterdir()) if projects_src.is_dir() else []:
        if child.is_dir() and (child / "bay.toml").is_file():
            in_fleet.add(child.name)
            _copy_in_fleet(src, fleet_head, child.name, pins, locks.get(child.name), out)

    for stem, raw in locks.items():
        if stem in in_fleet:
            continue
        _copy_repo_project(cx, tmp, stem, raw, pins, out, cwd=cwd)
    return out


def lock_files(fleet_root: Path) -> list[tuple[str, Path]]:
    """``(project, lock path)`` for every lock: ``projects/<name>/bay.lock``, or the
    flat ``projects/<name>.lock`` of a fleet a writing verb has not moved yet."""
    projects = fleet_root / PROJECTS_DIR
    if not projects.is_dir():
        return []
    found = {p.parent.name: p for p in projects.glob(f"*/{LOCK_FILE}")}
    for flat in projects.glob(f"*{LOCK_SUFFIX}"):
        if flat.is_file():
            found.setdefault(flat.name[: -len(LOCK_SUFFIX)], flat)
    return sorted(found.items())


def _write_lock(out: _Copy, name: str, raw: Mapping[str, Any]) -> None:
    path = out.root / PROJECTS_DIR / name / LOCK_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(raw, indent=2) + "\n")


def _copy_repo_project(
    cx: Context,
    tmp: Path,
    stem: str,
    raw: Mapping[str, Any],
    pins: Mapping[str, str],
    out: _Copy,
    *,
    cwd: Path | None,
) -> None:
    """Extract a repo project at its pin into ``tmp/checkouts/<name>``."""
    name = str(raw.get("name") or stem)
    commit = pins.get(name) or raw.get("commit")
    if not commit:
        out.notes.append(f"{name} has no pinned commit yet, so it is left out")
        out.unpinned.append(name)
        return
    repo = raw.get("repo")
    if not repo:
        out.problems.append(
            f"{name}: {PROJECTS_DIR}/{name}/{LOCK_FILE} names no repo, and there is no "
            f"{PROJECTS_DIR}/{name}/bay.toml in the fleet"
        )
        return
    found = reposource.find_commit(cx.fleet_root, str(repo), str(commit), cwd=cwd)
    if found.path is None or found.commit is None:
        out.problems.append(f"{name}: {found.problem}; push it, or fix the lock")
        return
    checkout, full = found.path, found.commit
    toml_rel = str(raw.get("toml_path", "bay.toml"))
    data = gitrepo.show_file(checkout, full, toml_rel)
    if data is None:
        out.problems.append(f"{name}: {toml_rel} is not in commit {full[:12]}")
        return
    try:
        doc = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        doc = {}
    toml_dir = str(Path(toml_rel).parent)
    rels = [toml_rel, *(_join(toml_dir, m) for m in _mount_sources(doc))]
    rels = [r for r in dict.fromkeys(rels) if gitrepo.has_path(checkout, full, r)]
    dest = tmp / "checkouts" / name
    try:
        gitrepo.extract(checkout, full, rels, dest)
    except gitrepo.GitError as exc:
        out.problems.append(f"{name}: cannot read commit {full[:12]}: {exc}")
        return
    out.labels[str(dest)] = f"{name}@{full[:12]}"
    pinned = copy.deepcopy(dict(raw))
    pinned["commit"] = full
    _write_lock(out, stem, pinned)
    out.checkouts[name] = dest
    out.commits[name] = full
    _map_files(name, doc, (dest / toml_rel).parent, pinned, out)


def _map_files(
    name: str, doc: Mapping[str, Any], toml_dir: Path, lock: Mapping[str, Any] | None, out: _Copy
) -> None:
    """Copy each file mounted from beside the bay.toml to ``files/<target>`` in the copy.

    One ``<target>`` per env, as the compiler reads it: the adopted path that
    the lock records for that env, else ``<name>/<from>``. An env that the lock
    records and the bay.toml no longer has keeps its adopted path. A ``from``
    that is not beside the toml is left alone: the compiler then reads the old
    place ``files/<target>``.
    """
    adopted: dict[str, dict[str, str]] = {}
    for env, record in ((lock or {}).get("envs") or {}).items():
        files = ((record or {}).get("adopted") or {}).get("files") or {}
        adopted[str(env)] = {str(key): str(target) for key, target in files.items()}
    deploy = doc.get("deploy")
    envs = [str(e) for e in deploy] if isinstance(deploy, Mapping) else []
    for rel in _mount_sources(doc):
        source = toml_dir / rel
        if not source.exists() or ".." in Path(rel).parts:
            continue
        own = f"{name}/{rel}"
        targets = {files[rel] for files in adopted.values() if rel in files}
        targets |= {own for env in envs if rel not in adopted.get(env, {})}
        for target in sorted(targets or {own}):
            dest = out.root / FILES_DIR / target
            if dest.is_dir() and not dest.is_symlink():
                shutil.rmtree(dest)
            elif dest.exists() or dest.is_symlink():
                dest.unlink()
            dest.parent.mkdir(parents=True, exist_ok=True)
            if source.is_dir():
                shutil.copytree(source, dest, symlinks=True)
            else:
                shutil.copy2(source, dest)


def _copy_box_group_vars(src: Path, root: Path) -> None:
    """Copy the plain group_vars of every group but ``all`` into the scratch fleet.

    The compile reads box flags there (``bay_cli.boxvars``). A vault file and a
    ``secrets*``/``vault*`` file are left out: nothing in the compile reads them.
    """
    base = src / "group_vars"
    if not base.is_dir():
        return
    for entry in sorted(base.iterdir()):
        if entry.name == "all":
            continue
        if entry.is_dir():
            paths = sorted([*entry.glob("*.yml"), *entry.glob("*.yaml")])
            dest_dir = root / "group_vars" / entry.name
            # Also with no plain file in it: the folder hides a flat <group>.yml.
            dest_dir.mkdir(parents=True, exist_ok=True)
        elif entry.suffix in (".yml", ".yaml"):
            paths = [entry]
            dest_dir = root / "group_vars"
        else:
            continue
        for path in paths:
            if path.name.startswith(("secrets", "vault")) or not path.is_file():
                continue
            try:
                head = path.read_bytes()[:64]
            except OSError:
                continue
            if head.lstrip().startswith(b"$ANSIBLE_VAULT"):
                continue
            dest_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest_dir / path.name)


def _copy_files_tree(src: Path, fleet_head: str | None, out: _Copy) -> None:
    """Copy the fleet's ``files/`` tree: at its HEAD, or as it is when not a git repo."""
    if fleet_head is None:
        if (src / FILES_DIR).is_dir():
            shutil.copytree(src / FILES_DIR, out.root / FILES_DIR, symlinks=True)
        return
    if not gitrepo.has_path(src, fleet_head, FILES_DIR):
        return
    try:
        gitrepo.extract(src, fleet_head, [FILES_DIR], out.root)
    except gitrepo.GitError as exc:
        out.problems.append(f"{FILES_DIR}: cannot read fleet commit {fleet_head[:12]}: {exc}")


def _copy_in_fleet(
    src: Path,
    fleet_head: str | None,
    name: str,
    pins: Mapping[str, str],
    lock: Mapping[str, Any] | None,
    out: _Copy,
) -> None:
    """Copy ``projects/<name>/`` as the fleet repo holds it at the project's pin."""
    scope = f"{PROJECTS_DIR}/{name}"
    if fleet_head is None:
        out.notes.append(f"{name}: the fleet is not a git repo, so its files are read as they are")
        shutil.copytree(src / scope, out.root / scope, symlinks=True)
        if lock is not None:
            _write_lock(out, name, lock)  # a flat lock of a format 1 fleet too
        _map_in_fleet(name, lock, out)
        return
    commit = pins.get(name) or (lock or {}).get("commit")
    if not commit:
        commit = fleet_head
        out.notes.append(
            f"{name} lives in the fleet and has no pinned commit; read at the fleet's HEAD"
        )
    full = gitrepo.resolve_commit(src, str(commit))
    if full is None:
        out.problems.append(f"{name}: commit {str(commit)[:12]} is not in the fleet repo")
        return
    if not gitrepo.has_path(src, full, f"{scope}/bay.toml"):
        if (lock or {}).get("commit") or name in pins:
            out.problems.append(f"{name}: {scope}/bay.toml is not in fleet commit {full[:12]}")
        else:
            out.notes.append(f"{name}: {scope}/bay.toml is not committed, so it is left out")
        return
    try:
        gitrepo.extract(src, full, [scope], out.root)
    except gitrepo.GitError as exc:
        out.problems.append(f"{name}: cannot read fleet commit {full[:12]}: {exc}")
        return
    # The lock is the pin as it is now, not the copy the pinned commit held.
    stale = out.root / scope / LOCK_FILE
    if stale.exists():
        stale.unlink()
    if lock is not None:
        _write_lock(out, name, lock)
    out.commits[name] = gitrepo.last_change(src, scope_spec(name), full) or full
    if fleet_head is not None and fleet_head != full:
        _refresh_mounted_files(src, fleet_head, name, out)
    _map_in_fleet(name, lock, out)


def _refresh_mounted_files(src: Path, fleet_head: str, name: str, out: _Copy) -> None:
    """Replace each file the project mounts from beside its bay.toml by the fleet HEAD's.

    The deploy copies config files from the fleet at HEAD, not at the pin of
    the project, so HEAD decides the files: a file moved beside the toml
    after the pin is read from there. A file HEAD does not hold beside the
    toml stays as the pin has it (or is absent, and the compiler reads the old
    place ``files/<name>/<from>`` at HEAD).
    """
    scope = f"{PROJECTS_DIR}/{name}"
    try:
        doc = tomllib.loads((out.root / scope / "bay.toml").read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return  # fleet.load_inputs reports it
    for rel in dict.fromkeys(_mount_sources(doc)):
        if ".." in Path(rel).parts or not gitrepo.has_path(src, fleet_head, f"{scope}/{rel}"):
            continue
        dest = out.root / scope / rel
        if dest.is_dir() and not dest.is_symlink():
            shutil.rmtree(dest)
        elif dest.exists() or dest.is_symlink():
            dest.unlink()
        try:
            gitrepo.extract(src, fleet_head, [f"{scope}/{rel}"], out.root)
        except gitrepo.GitError as exc:
            out.problems.append(f"{name}: cannot read {scope}/{rel} at fleet HEAD: {exc}")


def _map_in_fleet(name: str, lock: Mapping[str, Any] | None, out: _Copy) -> None:
    toml = out.root / PROJECTS_DIR / name / "bay.toml"
    try:
        doc = tomllib.loads(toml.read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return  # fleet.load_inputs reports it
    _map_files(name, doc, toml.parent, lock, out)


def uncommitted_notes(fleet_root: Path) -> list[str]:
    """One note per uncommitted fleet file that a mount could read. Never a blocker.

    The deploy copies config files from the scratch copy at the fleet's
    commit (``bay_config_files_root``), so an untracked or changed file under
    ``files/`` or in a project folder (its ``bay.toml`` and ``bay.lock`` aside:
    the plan reads those on its own) is not deployed.
    """
    specs = [
        FILES_DIR,
        PROJECTS_DIR,
        f":(exclude){PROJECTS_DIR}/*/{LOCK_FILE}",
        f":(exclude){PROJECTS_DIR}/*/bay.toml",
        f":(exclude){PROJECTS_DIR}/*{LOCK_SUFFIX}",
    ]
    return [
        f"uncommitted file {rel} is not deployed; commit it first"
        for rel in gitrepo.uncommitted_paths(fleet_root, specs)
    ]


def _override_boxes(root: Path, boxes: Mapping[str, Mapping[str, str]]) -> None:
    """Set the box of some ``{project: {env: box}}`` in the scratch locks.

    A plan with a ``move`` step compiles the project on its WANTED box; the
    fleet's own lock is never touched.
    """
    for name, envs in boxes.items():
        path = root / PROJECTS_DIR / name / LOCK_FILE
        try:
            raw = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        for env, box in envs.items():
            raw.setdefault("envs", {}).setdefault(env, {})["box"] = box
        path.write_text(json.dumps(raw, indent=2) + "\n")


def _drop_projects(made: _Copy, drop: Mapping[str, Collection[str] | None]) -> None:
    """Leave projects, or some envs of them, out of the scratch copy (``bay remove``).

    ``{project: None}`` drops the whole project folder; ``{project: {env, ...}}``
    drops those env records from its scratch lock (the bay.toml read must
    have no ``[deploy.<env>]`` left, or the compile keeps the env). The
    fleet's own files are never touched.
    """
    for name, envs in drop.items():
        folder = made.root / PROJECTS_DIR / name
        if envs is None:
            shutil.rmtree(folder, ignore_errors=True)
            made.checkouts.pop(name, None)
            made.commits.pop(name, None)
            if name in made.unpinned:
                made.unpinned.remove(name)
            continue
        path = folder / LOCK_FILE
        try:
            raw = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        for env in envs:
            (raw.get("envs") or {}).pop(env, None)
        path.write_text(json.dumps(raw, indent=2) + "\n")


def _owners(inputs: Any) -> dict[str, str]:
    """``{container: project}`` for every project the compile read."""
    primary = str(inputs.fleet.get("primary_env", "production"))
    out: dict[str, str] = {}
    for name, project in sorted(inputs.projects.items()):
        raw = {
            "envs": {
                env: {"adopted": {"containers": dict(project.lock_env(env).containers)}}
                for env in project.doc.get("deploy") or {}
            }
        }
        for names in project_containers(name, project.doc, raw, primary).values():
            for container in names.values():
                out.setdefault(container, name)
    return out


@contextmanager
def compiled_fleet(
    cx: Context,
    pins: Mapping[str, str] | None = None,
    *,
    cwd: Path | None = None,
    boxes: Mapping[str, Mapping[str, str]] | None = None,
    drop: Mapping[str, Collection[str] | None] | None = None,
) -> Iterator[Compiled]:
    """Compile the fleet with every project at its pin (``pins`` overrides some).

    ``cwd`` is where the command ran: a repo project whose checkout is there
    is read from it, the others from the fleet's repo cache. ``boxes``
    (``{project: {env: box}}``) places a moving project on its new box.
    ``drop`` leaves projects or some of their envs out (:func:`_drop_projects`).
    """
    from bay_cli import compiler
    from bay_cli.fleet import FleetError, load_inputs

    layout.note_pending(cx.fleet_root)
    with tempfile.TemporaryDirectory(prefix="bay-plan-") as tmp:
        work = Path(tmp)
        made = _materialize(cx, work, pins or {}, cwd=cwd)
        if boxes:
            _override_boxes(made.root, boxes)
        if drop:
            _drop_projects(made, drop)
        errors = list(made.problems)
        notes = list(made.notes)
        result = None
        owners: dict[str, str] = {}
        if not errors:
            try:
                inputs = load_inputs(made.root, checkouts=made.checkouts)
                result = compiler.compile_fleet(inputs)
                owners = _owners(inputs)
            except (FleetError, compiler.CompileError) as exc:
                errors.extend(exc.lines)
        if result is not None:
            notes.extend(result.notes)
        cleaned = []
        for line in errors:
            for path, label in made.labels.items():
                line = line.replace(path, label)
            cleaned.append(line.replace(str(made.root) + "/", ""))
        yield Compiled(
            result=result,
            errors=cleaned,
            workdir=work,
            notes=notes,
            commits=dict(made.commits),
            unpinned=list(made.unpinned),
            uncommitted=uncommitted_notes(cx.fleet_root) if gitrepo.head(cx.fleet_root) else [],
            owners=owners,
        )


# ── PINNED on disk ──────────────────────────────────────────────────────────

_COMMIT_RE = re.compile(r"[0-9a-f]{7,64}")


def services_at(cx: Context, commit: str) -> dict[str, Any] | None:
    """The services file the fleet held at ``commit``, or None.

    None when the local fleet repo does not know the commit, and for a file
    that bay did not write (a fleet before ``bay import``): its entries have
    another form, so a compare would say nothing.
    """
    import yaml

    from bay_cli import compiler

    if not _COMMIT_RE.fullmatch(commit):
        return None  # it comes from a box: never an option or a path for git
    raw = gitrepo.show_file(cx.fleet_root, commit, GENERATED_SERVICES.as_posix())
    if raw is None:
        return None
    try:
        recorded, body = compiler.split_header(raw.decode("utf-8"))
        data = yaml.safe_load(body)
    except (UnicodeDecodeError, yaml.YAMLError):
        return None
    return data if recorded is not None and isinstance(data, dict) else None


def current_services(cx: Context) -> tuple[dict[str, Any], str]:
    """The fleet's services file and its state.

    State: ``missing`` (no file), ``generated`` (bay wrote it, hash matches),
    ``edited`` (bay wrote it, then a hand edit), ``foreign`` (bay never wrote it).
    """
    import yaml

    from bay_cli import compiler

    path = cx.fleet_root / GENERATED_SERVICES
    if not path.is_file():
        return {}, "missing"
    text = path.read_text()
    recorded, body = compiler.split_header(text)
    data = yaml.safe_load(body) or {}
    if not isinstance(data, dict):
        data = {}
    if recorded is None:
        return data, "foreign"
    if recorded != compiler.body_digest(body):
        return data, "edited"
    return data, "generated"


# ── Steps ───────────────────────────────────────────────────────────────────


def _entries(data: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for section in ("accessories", "services"):
        block = data.get(section) or {}
        if isinstance(block, Mapping):
            for key, value in block.items():
                if isinstance(value, Mapping):
                    out[str(key)] = dict(value)
    return out


def _named_volumes(entry: Mapping[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for spec in entry.get("volumes") or []:
        if not isinstance(spec, str):
            continue
        src, _, rest = spec.partition(":")
        if not src or src.startswith(("/", ".", "{", "~")):
            continue
        out[src] = rest
    return out


def _secret_names(name: str, entry: Mapping[str, Any]) -> set[str]:
    env = entry.get("env")
    secret = env.get("secret") if isinstance(env, Mapping) else None
    prefix = name.upper().replace("-", "_")
    if isinstance(secret, list):
        return {f"{prefix}_{k}" for k in secret}
    if isinstance(secret, Mapping):
        return {str(v) for v in secret.values()}
    return set()


def _step(
    kind: str,
    action: str,
    risk: str,
    reason: str,
    *,
    container: str | None = None,
    resource: str | None = None,
    project: str | None = None,
    source: str = "compile",
) -> dict[str, Any]:
    return {
        "id": "",
        "kind": kind,
        "container": container,
        "resource": resource,
        "project": project,
        "action": action,
        "risk": risk,
        "reason": reason,
        "source": source,
    }


def _changed_keys(old: Mapping[str, Any], new: Mapping[str, Any]) -> list[str]:
    return sorted(k for k in set(old) | set(new) if old.get(k) != new.get(k))


_TOKEN_KEY_RE = re.compile(r"secrets\.([A-Za-z0-9_]+)")


def repo_change_notes(
    current: Mapping[str, Any], wanted: Mapping[str, Any], steps: list[dict[str, Any]]
) -> list[str]:
    """One note for each build container of ``steps`` whose build repo changes.

    ``current`` is the fleet's compiled services file, which is what the boxes
    build from now; ``wanted`` is the new compile. The repos are compared in the
    normal form (:func:`bay_cli.reposource.same_repo`), so ``git@host:o/r`` and
    ``https://host/o/r.git`` are no change. Tokens in a URL are redacted. A
    ``registry`` build is left out: Bay does not clone its repo. Notes are not
    hashed into the plan id, and the container step stays as it is.
    """
    from bay_cli.reposource import redact_url, same_repo

    old_all, new_all = _entries(current), _entries(wanted)
    stepped = {str(s["container"]) for s in steps if s.get("container")}
    out: list[str] = []
    for name in sorted(stepped):
        old_build = (old_all.get(name) or {}).get("build")
        new_build = (new_all.get(name) or {}).get("build")
        if not isinstance(old_build, Mapping) or not isinstance(new_build, Mapping):
            continue
        old_repo, new_repo = str(old_build.get("repo") or ""), str(new_build.get("repo") or "")
        if not old_repo or not new_repo or same_repo(old_repo, new_repo):
            continue
        strategy = str(new_build.get("strategy") or "")
        if strategy == "registry":
            continue
        # A remote build runs on the build server (a push or a trigger file) and
        # sends its image to the deployment boxes with a pull signal; only the
        # deployment box recreates the container. A local build does all on the box.
        if strategy in ("remote", "push"):
            where = (
                "The build server builds from the new repo from the next push or trigger "
                "file; the deployment box recreates the container when it gets the pull signal."
            )
        else:
            where = "The box builds from the new repo from the next push."
        token = _TOKEN_KEY_RE.search(str(new_build.get("token") or ""))
        if token:
            access = f"Give the token {token.group(1)} read access to the new repo"
        elif new_build.get("token"):
            access = "Give its token read access to the new repo"
        else:
            access = "Add the box's deploy key to the new repo"
        out.append(
            f"{name}: the build repo changes from {redact_url(old_repo)} to "
            f"{redact_url(new_repo)}. {where} "
            f"{access} and create its push webhook first."
        )
    return out


#: Build keys that only the build side reads (the hold guard, docs/plan.md,
#: and ``bay_project``, which only the webhook receiver's sibling fan-out
#: reads). The container hash leaves the whole ``build`` table out, so a
#: change of these alone recreates nothing; ``bay up`` still writes them to
#: the box. ``bay adopt`` of a project with two own builds swaps
#: ``bay_project`` for ``bay_toml_path``.
_HOLD_KEYS = (
    "bay_toml_hash", "bay_build_hash", "bay_toml_path", "bay_toml_files", "bay_project",
)


def _backup_only(old: Mapping[str, Any], new: Mapping[str, Any]) -> bool:
    """True when two entries differ only in their ``backup`` block.

    The backup role reads ``backup``; the container spec does not. So such a
    change installs or changes a timer and recreates nothing.
    """
    return {k: v for k, v in old.items() if k != "backup"} == {
        k: v for k, v in new.items() if k != "backup"
    }


def _hold_only(old: Mapping[str, Any], new: Mapping[str, Any]) -> bool:
    """True when two entries differ only in the hold-guard keys of ``build``.

    That is the case right after ``bay adopt``: the bay.toml moved into the
    app repo, so the build gains the hash of the file, and nothing else
    changes.
    """

    def strip(entry: Mapping[str, Any]) -> dict[str, Any]:
        out = dict(entry)
        build = out.get("build")
        if isinstance(build, Mapping):
            out["build"] = {k: v for k, v in build.items() if k not in _HOLD_KEYS}
        return out

    return strip(old) == strip(new)


def _egress_fleet(entry: Mapping[str, Any]) -> bool:
    egress = entry.get("egress")
    return isinstance(egress, Mapping) and egress.get("fleet") == "web"


def _egress_fleet_step(
    name: str, old: Mapping[str, Any], new: Mapping[str, Any], *, project: str | None
) -> dict[str, Any] | None:
    """A step of its own when bay.toml ``egress_fleet`` is added or removed.

    The key changes the box firewall, not the container: its spec and config
    hash stay, so the reconciler recreates nothing and the box check predicts
    no step. Without this step the plan would only say ``changed: egress``.
    An opening is ``shared``, like a tailnet allowlist change: it lets one
    project's container reach the sites of every project on the fleet's
    boxes, so ``bay approve`` must name a reason. A closing is ``safe``.
    """
    before, after = _egress_fleet(old), _egress_fleet(new)
    if before == after:
        return None
    if after:
        return _step(
            "container",
            "update",
            "shared",
            f'egress_fleet = "web" added: {name} may open tcp 80 and 443 on the public '
            "address of every fleet box, its own box too; bay up opens the box firewall "
            "for it, without a recreate",
            container=name,
            project=project,
        )
    return _step(
        "container",
        "update",
        "safe",
        f"egress_fleet removed: {name} may no longer open the fleet's public web ports; "
        "bay up closes them in the box firewall, without a recreate",
        container=name,
        project=project,
    )


def _egress_ports(entry: Mapping[str, Any]) -> list[int]:
    egress = entry.get("egress")
    ports = egress.get("ports") if isinstance(egress, Mapping) else None
    return sorted(int(p) for p in ports) if isinstance(ports, list) else []


def _egress_ports_step(
    name: str, old: Mapping[str, Any], new: Mapping[str, Any], *, project: str | None
) -> dict[str, Any] | None:
    """A step of its own when bay.toml ``egress_ports`` is added, changed or removed.

    Like ``egress_fleet``, the key changes the box firewall, not the container:
    its spec and config hash stay, so nothing is recreated. Every change is
    ``shared`` and needs an approval with a reason. A new or changed list can
    cut a connection the container opens today, and a removed list lets the
    container reach every public port again.
    """
    before, after = _egress_ports(old), _egress_ports(new)
    if before == after:
        return None
    listed = ", ".join(str(p) for p in after)
    if after and not before:
        reason = (
            f"egress_ports added: {name} may open new connections to public addresses only "
            f"on tcp {listed}, plus dns to its resolvers; other ports, other UDP and QUIC "
            "are dropped; bay up changes the box firewall, without a recreate"
        )
    elif after:
        reason = (
            f"egress_ports changed: {name} may open new connections to public addresses only "
            f"on tcp {listed}, plus dns to its resolvers; bay up changes the box firewall, "
            "without a recreate"
        )
    elif new.get("egress") is None:
        reason = (
            f"egress_ports removed together with egress: {name} leaves the egress firewall "
            "and its own network"
        )
    else:
        reason = (
            f"egress_ports removed: {name} may open new connections to every public port "
            "again; bay up changes the box firewall, without a recreate"
        )
    return _step("container", "update", "shared", reason, container=name, project=project)


#: Who can reach a container, by :func:`_reach`.
_REACH_WORDS = ("no route", "tailnet only", "public")


def _reach(entry: Mapping[str, Any]) -> int:
    """0: no route (an ``internal`` service). 1: only the tailnet. 2: the internet.

    A routed entry with no ``access`` is public, as the traefik role reads it.
    """
    access = entry.get("access")
    if access == "vpn":
        return 1
    return 2 if access == "public" or entry.get("domains") else 0


def _paths(entry: Mapping[str, Any], key: str) -> list[str]:
    value = entry.get(key)
    return [str(p) for p in value] if isinstance(value, list) else []


def _has_password(entry: Mapping[str, Any]) -> bool:
    middleware = entry.get("middleware")
    return isinstance(middleware, Mapping) and bool(middleware.get("basic_auth"))


def _exposure_step(
    name: str, old: Mapping[str, Any], new: Mapping[str, Any], *, project: str | None
) -> dict[str, Any] | None:
    """A step of its own when more people can reach a container that exists.

    ``shared``, so ``bay approve`` must name a reason, when the access gets wider
    (no route, tailnet only, public), the password goes, a locked path of a
    public site is locked no more, or a path of a tailnet site opens. A narrower
    exposure is only the ``safe`` container update, and so is a new container:
    else every first deploy of a site would need an approval.
    """
    before, after = _reach(old), _reach(new)
    if after == 0:
        return None
    wider: list[str] = []
    if after > before:
        wider.append(f"the access goes from {_REACH_WORDS[before]} to {_REACH_WORDS[after]}")
    if _has_password(old) and not _has_password(new):
        wider.append("the password is removed")
    locked = _paths(old, "vpn_routes") if before == 2 else []
    if after == 2:
        unlocked = [p for p in locked if p not in _paths(new, "vpn_routes")]
        if unlocked:
            wider.append(f"{', '.join(unlocked)} is no longer locked to the tailnet")
    else:
        # A site that was public had every path open but the locked ones.
        shut = _paths(old, "public_routes")
        opened = [
            p
            for p in _paths(new, "public_routes")
            if (p in locked if before == 2 else p not in shut)
        ]
        if opened:
            wider.append(f"{', '.join(opened)} opens to the public")
    if not wider:
        return None
    return _step(
        "container",
        "update",
        "shared",
        f"more people can reach {name}: {'; '.join(wider)}",
        container=name,
        project=project,
    )


def _pitr_of(entry: Mapping[str, Any]) -> Mapping[str, Any] | None:
    backup = entry.get("backup")
    pitr = backup.get("pitr") if isinstance(backup, Mapping) else None
    return pitr if isinstance(pitr, Mapping) else None


def _pitr_step(
    name: str, old: Mapping[str, Any], new: Mapping[str, Any], *, project: str | None
) -> dict[str, Any] | None:
    """A step of its own when ``pitr`` of a database backup is switched on or off.

    The compiler appends the archive settings to the Postgres command and
    mounts the spool volume, so the container is recreated: Postgres restarts
    once and every client loses its connections. That needs an approval with
    a reason, so the risk is ``shared`` (verdict approve). No data is touched,
    so it is not ``destructive`` (which would also hold the step on a dirty
    fleet). A change of only ``keep_days`` or ``base_hour`` is a ``backup``
    step and recreates nothing; a new container with pitr starts with it, so
    it restarts nothing either.
    """
    before, after = _pitr_of(old), _pitr_of(new)
    if (before is None) == (after is None):
        return None
    if after is not None:
        reason = (
            f"Postgres restarts once to switch WAL archiving on ({name} "
            f"restarts, its clients lose their connections); bay up mounts the spool volume "
            f"{after.get('spool_volume')}, and the backup role (backup_enabled: true on the "
            f"box env) ships the WAL every 5 minutes and takes a daily base backup, for a "
            f"restore window of {after.get('keep_days')} days"
        )
    else:
        assert before is not None
        reason = (
            f"Postgres restarts once to switch WAL archiving off ({name} "
            f"restarts, its clients lose their connections); bay up removes the shipping, base "
            f"backup and maintenance timers; the spool volume {before.get('spool_volume')} "
            f"(with any WAL not shipped yet) and the restic repo stay"
        )
    return _step("container", "update", "shared", reason, container=name, project=project)


def _tailnet_host_steps(
    name: str, old: Mapping[str, Any], new: Mapping[str, Any], *, project: str | None
) -> list[dict[str, Any]]:
    """One ``tailnet_host`` step per bay.toml ``tailnet_hosts`` name added or removed.

    Risk ``shared``, so ``bay approve`` must name a reason, both ways: the
    step restarts Headscale, which changes DNS for every tailnet device, and
    an added name needs a public A record that Bay cannot check (a first
    HTTP-01 try without it burns the Let's Encrypt limit). ``bay up`` adds
    the ingress box to its scope and the headscale tag, like a route step.
    """
    before = [str(h) for h in old.get("tailnet_domains") or []]
    after = [str(h) for h in new.get("tailnet_domains") or []]
    steps: list[dict[str, Any]] = []
    for host in after:
        if host in before:
            continue
        steps.append(
            _step(
                "tailnet_host",
                "tailnet_host_added",
                "shared",
                f"tailnet host {host} added to {name}: served only on the tailnet "
                "listener (websecure_tailnet) of its box; Headscale restarts (new DNS "
                "record to the box's tailnet address); the public A record must point "
                "at the box's public address first, for the HTTP-01 certificate",
                container=name,
                resource=host,
                project=project,
            )
        )
    for host in before:
        if host in after:
            continue
        steps.append(
            _step(
                "tailnet_host",
                "tailnet_host_removed",
                "shared",
                f"tailnet host {host} removed from {name}: its router goes; Headscale "
                "restarts (DNS record removed); delete the public A record by hand",
                container=name,
                resource=host,
                project=project,
            )
        )
    return steps


def _container_steps(
    name: str,
    old: dict[str, Any] | None,
    new: dict[str, Any] | None,
    *,
    project: str | None,
    running: set[str] | None,
) -> list[dict[str, Any]]:
    if old is None and new is not None:
        created = [
            _step("container", "create", "safe", "new container", container=name, project=project)
        ]
        opened = _egress_fleet_step(name, {}, new, project=project)
        limited = _egress_ports_step(name, {}, new, project=project)
        return (
            created
            + ([opened] if opened is not None else [])
            + ([limited] if limited is not None else [])
            + _tailnet_host_steps(name, {}, new, project=project)
        )
    if new is None:
        return [
            _step(
                "container",
                "remove",
                "destructive",
                "container removed; its volumes stay on the box",
                container=name,
                project=project,
            )
        ] + _tailnet_host_steps(name, old or {}, {}, project=project)
    assert old is not None
    steps = [
        _step(
            "container",
            "update",
            "safe",
            "changed: " + ", ".join(_changed_keys(old, new)),
            container=name,
            project=project,
        )
    ]

    exposure_step = _exposure_step(name, old, new, project=project)
    if exposure_step is not None:
        steps.append(exposure_step)
    fleet_step = _egress_fleet_step(name, old, new, project=project)
    if fleet_step is not None:
        steps.append(fleet_step)
    ports_step = _egress_ports_step(name, old, new, project=project)
    if ports_step is not None:
        steps.append(ports_step)
    pitr_step = _pitr_step(name, old, new, project=project)
    if pitr_step is not None:
        steps.append(pitr_step)
    steps.extend(_tailnet_host_steps(name, old, new, project=project))

    old_vols, new_vols = _named_volumes(old), _named_volumes(new)
    gone = sorted(set(old_vols) - set(new_vols))
    added = sorted(set(new_vols) - set(old_vols))
    # The WAL spool of pitr comes and goes with the pitr step above. It holds
    # no database data, so its removal is not destructive (that would also
    # hold the switch-off on a dirty fleet), and it never pairs with another
    # volume as a rename.
    spools = {
        str(p["spool_volume"])
        for p in (_pitr_of(old), _pitr_of(new))
        if p is not None and p.get("spool_volume")
    }
    spool_gone = [v for v in gone if v in spools]
    spool_added = [v for v in added if v in spools]
    gone = [v for v in gone if v not in spools]
    added = [v for v in added if v not in spools]
    for vol in spool_gone:
        steps.append(
            _step(
                "volume",
                "remove",
                "safe",
                f"the WAL spool volume {vol} is no longer mounted; it stays on the box "
                "with any WAL file not shipped yet (remove it by hand)",
                container=name,
                resource=vol,
                project=project,
            )
        )
    for vol in spool_added:
        steps.append(
            _step(
                "volume", "create", "safe", f"new volume {vol}",
                container=name, resource=vol, project=project,
            )
        )
    if gone and len(gone) == len(added):
        for before, after in zip(gone, added, strict=True):
            steps.append(
                _step(
                    "volume",
                    "rename",
                    "destructive",
                    f"volume {before} becomes {after}; a rename is a delete in disguise: "
                    f"the data stays in {before} and {after} starts empty",
                    container=name,
                    resource=before,
                    project=project,
                )
            )
    else:
        for vol in gone:
            steps.append(
                _step(
                    "volume",
                    "remove",
                    "destructive",
                    f"volume {vol} is no longer mounted; its data is left behind",
                    container=name,
                    resource=vol,
                    project=project,
                )
            )
        for vol in added:
            steps.append(
                _step(
                    "volume",
                    "create",
                    "safe",
                    f"new volume {vol}",
                    container=name,
                    resource=vol,
                    project=project,
                )
            )
    for vol in sorted(set(old_vols) & set(new_vols)):
        if old_vols[vol] != new_vols[vol]:
            steps.append(
                _step(
                    "volume",
                    "update",
                    "safe",
                    f"volume {vol} is mounted at a new path; the data stays",
                    container=name,
                    resource=vol,
                    project=project,
                )
            )

    old_db = old.get("database") if isinstance(old.get("database"), Mapping) else None
    new_db = new.get("database") if isinstance(new.get("database"), Mapping) else None
    if old_db and not new_db:
        steps.append(
            _step(
                "database",
                "remove",
                "destructive",
                f"the container loses database {old_db.get('name')}; the data stays in it",
                container=name,
                resource=str(old_db.get("name")),
                project=project,
            )
        )
    elif new_db and not old_db:
        steps.append(
            _step(
                "database",
                "create",
                "safe",
                f"new database {new_db.get('name')} on {new_db.get('accessory')}",
                container=name,
                resource=str(new_db.get("name")),
                project=project,
            )
        )
    elif old_db and new_db:
        if old_db.get("accessory") != new_db.get("accessory"):
            steps.append(
                _step(
                    "database",
                    "move",
                    "destructive",
                    f"database {old_db.get('name')} moves from {old_db.get('accessory')} to "
                    f"{new_db.get('accessory')}; the data does not move with it",
                    container=name,
                    resource=str(old_db.get("name")),
                    project=project,
                )
            )
        if old_db.get("name") != new_db.get("name"):
            steps.append(
                _step(
                    "database",
                    "rename",
                    "destructive",
                    f"database {old_db.get('name')} becomes {new_db.get('name')}; the new one "
                    "starts empty",
                    container=name,
                    resource=str(old_db.get("name")),
                    project=project,
                )
            )
        if old_db.get("user") != new_db.get("user"):
            steps.append(
                _step(
                    "database_user",
                    "rename",
                    "destructive",
                    f"database user {old_db.get('user')} becomes {new_db.get('user')}",
                    container=name,
                    resource=str(old_db.get("user")),
                    project=project,
                )
            )

    for secret in sorted(_secret_names(name, old) - _secret_names(name, new)):
        in_use = running is None or name in running
        steps.append(
            _step(
                "secret",
                "remove",
                "destructive" if in_use else "safe",
                f"secret {secret} is no longer given to the container"
                + (" while it runs" if running is not None and in_use else "")
                + (" (the box was not read, so it may be running)" if running is None else ""),
                container=name,
                resource=secret,
                project=project,
            )
        )
    return steps


def diff_steps(
    current: Mapping[str, Any],
    wanted: Mapping[str, Any],
    *,
    project: str | None,
    mine: set[str],
    resources: set[str],
    running: set[str] | None,
    owners: Mapping[str, str] | None = None,
    running_scope: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Steps that turn the fleet's services file into the wanted one.

    ``mine`` are the containers of ``project``. A container in ``owners``
    (``{container: project}``) belongs to that project: its steps carry that
    project and keep their own risk, so a safe change of another project is
    safe here too. ``running`` names the containers that run, and is only
    known for the names in ``running_scope`` (the planned projects); for any
    other container it counts as not read. Only a container that no project
    owns is ``shared``: a change to it cannot be traced to one bay.toml.
    """
    owners = owners or {}
    old_all, new_all = _entries(current), _entries(wanted)
    steps: list[dict[str, Any]] = []
    for name in sorted(set(old_all) | set(new_all)):
        old, new = old_all.get(name), new_all.get(name)
        if old == new or (
            old is not None and new is not None and (_hold_only(old, new) or _backup_only(old, new))
        ):
            # A change of only the `backup` key is a backup step
            # (_backup_steps), not a container update: the reconciler does not
            # hash it, so no container is recreated.
            continue
        if name in resources:
            if new is None:
                steps.append(
                    _step(
                        "resource",
                        "remove",
                        "destructive",
                        f"shared resource {name} removed",
                        resource=name,
                    )
                )
            else:
                action = "create" if old is None else "update"
                what = (
                    "new" if old is None else "changed: " + ", ".join(_changed_keys(old or {}, new))
                )
                steps.append(
                    _step(
                        "resource",
                        action,
                        "shared",
                        f"shared resource {name}: {what}",
                        resource=name,
                    )
                )
        elif name in mine:
            steps.extend(_container_steps(name, old, new, project=project, running=running))
        elif name in owners:
            seen = running if running_scope is not None and name in running_scope else None
            steps.extend(_container_steps(name, old, new, project=owners[name], running=seen))
        else:
            if new is None:
                steps.append(
                    _step(
                        "container",
                        "remove",
                        "destructive",
                        "container that no project owns is removed; bay up writes that too",
                        container=name,
                    )
                )
                steps.extend(_tailnet_host_steps(name, old or {}, {}, project=None))
            else:
                action = "create" if old is None else "update"
                steps.append(
                    _step(
                        "container",
                        action,
                        "shared",
                        "container that no project owns changes; bay up writes that too",
                        container=name,
                    )
                )
                opened = _egress_fleet_step(name, old or {}, new, project=None)
                if opened is not None:
                    steps.append(opened)
                limited = _egress_ports_step(name, old or {}, new, project=None)
                if limited is not None:
                    steps.append(limited)
                steps.extend(_tailnet_host_steps(name, old or {}, new, project=None))
    if current.get("webhook") != wanted.get("webhook"):
        steps.append(
            _step("fleet", "update", "shared", "the deploy webhook changes", resource="webhook")
        )
    allowlist = _allowlist_step(current, wanted)
    if allowlist is not None:
        steps.append(allowlist)
    steps.extend(_job_steps(current, wanted, project=project, mine=mine, owners=owners))
    steps.extend(_backup_steps(current, wanted, project=project, mine=mine, owners=owners))
    steps.extend(_volume_owner_steps(current, wanted, project=project, mine=mine, owners=owners))
    for i, step in enumerate(steps, start=1):
        step["id"] = f"s{i}"
    return steps


def _allowlist_step(
    current: Mapping[str, Any], wanted: Mapping[str, Any]
) -> dict[str, Any] | None:
    """The ``tailnet`` step when the compiled ``tailnet_allowlist`` changes.

    PINNED against WANTED, like every other step, so a committed edit of
    ``[tailnet] allowlist`` shows too. Not set and an empty list are two
    settings; the order of the addresses means nothing.
    """

    def words(value: Any) -> str:
        if value is None:
            return "not set"
        return ", ".join(str(v) for v in value) or "empty"

    before, after = current.get("tailnet_allowlist"), wanted.get("tailnet_allowlist")
    if (before is None) == (after is None) and set(before or []) == set(after or []):
        return None
    return _step(
        "tailnet",
        "update",
        "shared",
        f"the tailnet allowlist changes from {words(before)} to {words(after)}; it replaces "
        "vpn_allowed_ips, the vpn-only allowlist of every box",
        resource="allowlist",
    )


def _box_part(data: Mapping[str, Any], names: set[str], *, hook: bool) -> dict[str, Any]:
    """The part of a services file that belongs to the containers ``names``.

    Their entries, jobs, backups and volume owners, the tailnet allowlist (every
    box enforces it), and with ``hook`` the deploy webhook.
    """
    out: dict[str, Any] = {}
    for section, owner_key in (
        ("accessories", None),
        ("services", None),
        ("jobs", "of"),
        ("volume_backups", "container"),
        ("volume_owners", "container"),
    ):
        block = data.get(section)
        if isinstance(block, Mapping):
            out[section] = {
                k: v
                for k, v in block.items()
                if isinstance(v, Mapping) and (str(v.get(owner_key)) if owner_key else k) in names
            }
    for key in ("tailnet_allowlist", *(("webhook",) if hook else ())):
        if key in data:
            out[key] = data[key]
    return out


#: In the reason of every :func:`catch_up_steps` step, and of no other step.
BEHIND_WORDS = "still runs fleet commit"


def catch_up_steps(
    cx: Context,
    boxes: Mapping[str, Any],
    box_env: str,
    in_scope: Collection[str],
    entries: Sequence[Mapping[str, Any]],
    current: Mapping[str, Any],
    wanted: Mapping[str, Any],
    planned: Sequence[Mapping[str, Any]],
    diff: Callable[[Mapping[str, Any], Mapping[str, Any]], list[dict[str, Any]]],
    host_map: Callable[[], Mapping[str, list[str]] | None],
) -> list[dict[str, Any]]:
    """The steps of boxes that run an older fleet commit than PINNED.

    A ``bay up`` writes the services file of the whole fleet and deploys only the
    boxes of its scope. On a box it skipped, PINNED moved and RUNNING did not,
    so PINNED against WANTED (``planned``) hides what the next run does there. For
    each box of ``in_scope`` this compares the services file of the box's own
    commit (the ``fleet_commit`` of its receipt in ``entries``) with WANTED, for
    the containers of that box, and returns each step that ``planned`` does not
    hold, with its own risk and with the box and the commit in the reason.

    Nothing for a box with no receipt or with a commit this repo does not know:
    :func:`bay_cli.scope.drift_notes` names those. ``diff`` is :func:`diff_steps`
    with the arguments of the plan. ``host_map`` is asked only when a box lags
    and the box env has more than one box; None there: no steps.
    """
    known: dict[str, dict[str, Any] | None] = {}
    behind: dict[str, tuple[str, dict[str, Any]]] = {}
    for entry in entries:
        receipt = entry.get("receipt")
        commit = str(receipt.get("fleet_commit") or "") if isinstance(receipt, Mapping) else ""
        if not commit:
            continue
        if commit not in known:
            known[commit] = services_at(cx, commit)
        base = known[commit]
        if base is not None and base != current:
            behind[str(entry.get("box"))] = (commit, base)
    if not behind:
        return []
    names = scopemod.env_boxes(boxes, box_env)
    hosts = host_map() if len(names) > 1 else {h: names for h in behind}
    if hosts is None:
        return []

    def key(step: Mapping[str, Any], *, words: bool) -> tuple[Any, ...]:
        # A safe step needs no approval, so one per container and action is enough.
        # A shared or destructive one counts as planned only with the same reason:
        # the box can be behind by more than the plan says.
        kept = ("kind", "action", "risk", "container", "resource")
        return (*(step.get(k) for k in kept), step.get("reason") if words else None)

    seen = {key(s, words=s.get("risk") != "safe") for s in planned}
    late: dict[tuple[Any, ...], tuple[dict[str, Any], list[str]]] = {}
    for name in names:
        if name not in in_scope:
            continue
        region = scopemod.region_of(boxes, name)
        for host, (commit, base) in sorted(behind.items()):
            if name not in hosts.get(host, []):
                continue
            here = {
                str(n): e
                for data in (base, wanted)
                for n, e in _entries(data).items()
                if scopemod.active_on(e, region)
            }
            hook = any("build" in e for e in here.values())
            for step in diff(
                _box_part(base, set(here), hook=hook), _box_part(wanted, set(here), hook=hook)
            ):
                same = key(step, words=step["risk"] != "safe")
                if same in seen:
                    continue
                where = f"box {name} {BEHIND_WORDS} {commit[:12]}"
                places = late.setdefault(same, (step, []))[1]
                if where not in places:
                    places.append(where)
    out = []
    for step, places in late.values():
        step["reason"] = f"{step['reason']}; {', '.join(places)}"
        out.append(step)
    return out


def _owner_of(
    container: Any, *, project: str | None, mine: set[str], owners: Mapping[str, str]
) -> str | None:
    if container in mine:
        return project
    return owners.get(str(container))


def _job_steps(
    current: Mapping[str, Any],
    wanted: Mapping[str, Any],
    *,
    project: str | None,
    mine: set[str],
    owners: Mapping[str, str],
) -> list[dict[str, Any]]:
    """One ``job`` step per scheduled job that is new, changed or gone (all safe).

    A job is not a container the reconciler runs: ``bay up`` installs its
    script and timer on the box of its main container (``of``).
    """
    raw_old, raw_new = current.get("jobs"), wanted.get("jobs")
    old_all: Mapping[str, Any] = raw_old if isinstance(raw_old, Mapping) else {}
    new_all: Mapping[str, Any] = raw_new if isinstance(raw_new, Mapping) else {}
    steps: list[dict[str, Any]] = []
    for name in sorted(set(old_all) | set(new_all)):
        old, new = old_all.get(name), new_all.get(name)
        if old == new:
            continue
        of = (new or old or {}).get("of")
        who = _owner_of(of, project=project, mine=mine, owners=owners)
        if old is None:
            schedule = (new or {}).get("schedule")
            action, reason = "create", f"new scheduled job of {of}: {schedule} UTC"
        elif new is None:
            action, reason = "remove", f"scheduled job of {of} removed; bay up stops its timer"
        else:
            action = "update"
            reason = "scheduled job changed: " + ", ".join(_changed_keys(old, new))
        steps.append(_step("job", action, "safe", reason, container=str(name), project=who))
    return steps


def _backup_steps(
    current: Mapping[str, Any],
    wanted: Mapping[str, Any],
    *,
    project: str | None,
    mine: set[str],
    owners: Mapping[str, str],
) -> list[dict[str, Any]]:
    """One ``backup`` step per backup target that is new, changed or gone (update).

    Risk ``safe``, but ``shared`` when restore history goes: a backup is removed
    from a container that stays, or it keeps fewer days. A backup that leaves
    with its container is ``safe`` here: the container step is destructive.

    Two kinds: volume backups (``volume_backups``) and database backups of an
    accessory (its ``backup`` block, from ``[services.<x>.backup]`` or a fleet
    resource). The backup role installs the scripts and timers; ``bay up``
    runs it (tag ``backup``) on every run since 2.23.2, so the step only
    tells. Since 2.24.0 the role also removes the timer and script of a target
    it installed that left the config; the restic repo stays.
    """
    raw_old, raw_new = current.get("volume_backups"), wanted.get("volume_backups")
    old_all: Mapping[str, Any] = raw_old if isinstance(raw_old, Mapping) else {}
    new_all: Mapping[str, Any] = raw_new if isinstance(raw_new, Mapping) else {}
    stays = set(_entries(wanted))
    steps: list[dict[str, Any]] = []
    for name in sorted(set(old_all) | set(new_all)):
        old, new = old_all.get(name), new_all.get(name)
        if old == new:
            continue
        container = (new or old or {}).get("container")
        who = _owner_of(container, project=project, mine=mine, owners=owners)
        risk = "safe"
        if old is None:
            reason = f"new volume backup of {name} ({container})"
        elif new is None:
            reason = (
                f"volume backup of {name} removed; the backup role removes its timer, "
                "the restic repo stays"
            )
            risk = "shared" if str(container) in stays else "safe"
        else:
            reason = f"volume backup of {name} changed: " + ", ".join(_changed_keys(old, new))
            fewer = _retain_lowered(old, new)
            if fewer is not None:
                reason, risk = f"{reason}; {fewer}", "shared"
        steps.append(
            _step("backup", "update", risk, reason, container=str(container), project=who)
        )

    def accessory_backups(data: Mapping[str, Any]) -> dict[str, Any]:
        block = data.get("accessories")
        if not isinstance(block, Mapping):
            return {}
        return {
            str(k): v["backup"]
            for k, v in block.items()
            if isinstance(v, Mapping) and v.get("backup")
        }

    old_acc, new_acc = accessory_backups(current), accessory_backups(wanted)
    for name in sorted(set(old_acc) | set(new_acc)):
        old, new = old_acc.get(name), new_acc.get(name)
        if old == new:
            continue
        who = _owner_of(name, project=project, mine=mine, owners=owners)
        method = (new if isinstance(new, Mapping) else old if isinstance(old, Mapping) else {}).get(
            "method", "auto"
        )
        risk = "safe"
        if old is None:
            reason = f"new database backup of {name} ({method})"
        elif new is None:
            reason = (
                f"database backup of {name} removed; the backup role removes its timer, "
                "the restic repo stays"
            )
            risk = "shared" if name in stays else "safe"
        elif isinstance(old, Mapping) and isinstance(new, Mapping):
            reason = f"database backup of {name} changed: " + ", ".join(_changed_keys(old, new))
        else:
            reason = f"database backup of {name} changed"
        fewer = _retain_lowered(old, new) if old is not None and new is not None else None
        if fewer is not None:
            reason, risk = f"{reason}; {fewer}", "shared"
        lowered = _pitr_days_lowered(old, new)
        if lowered is not None:
            # History that the next base run forgets cannot come back: approve.
            before_days, after_days = lowered
            reason = (
                f"{reason}; pitr goes down from {before_days} to {after_days} days: the next "
                f"base backup run deletes {before_days - after_days} day(s) of restore history "
                f"(base backups older than {after_days + 1} days, WAL older than "
                f"{after_days + 2} days), and it cannot come back"
            )
            risk = "shared"
        steps.append(_step("backup", "update", risk, reason, container=name, project=who))
    return steps


#: ``backup_retain`` of ``roles/backup/defaults/main.yml``: the days a backup with
#: no ``retain`` keeps. A fleet can set another value; the plan does not read it.
BACKUP_RETAIN_DEFAULT = 30


def _retain_lowered(old: Any, new: Any) -> str | None:
    """Words for a backup that keeps fewer days than before, or None.

    The next backup run then forgets the older copies.
    """

    def days(backup: Any) -> tuple[int, str] | None:
        value: Any = backup.get("retain") if isinstance(backup, Mapping) else None
        if value is None:
            return BACKUP_RETAIN_DEFAULT, f"{BACKUP_RETAIN_DEFAULT} (the default)"
        try:
            return int(value), str(int(value))
        except (TypeError, ValueError):
            return None

    before, after = days(old), days(new)
    if before is None or after is None or after[0] >= before[0]:
        return None
    return (
        f"it keeps {after[1]} days, not {before[1]}: the next backup run deletes the older "
        "copies, and they cannot come back"
    )


def _pitr_days_lowered(old: Any, new: Any) -> tuple[int, int] | None:
    """(old, new) ``keep_days`` of pitr when a database keeps pitr with fewer days."""
    if not isinstance(old, Mapping) or not isinstance(new, Mapping):
        return None
    before, after = old.get("pitr"), new.get("pitr")
    if not isinstance(before, Mapping) or not isinstance(after, Mapping):
        return None
    try:
        before_days, after_days = int(before.get("keep_days")), int(after.get("keep_days"))
    except (TypeError, ValueError):
        return None
    return (before_days, after_days) if after_days < before_days else None


def _volume_owner_steps(
    current: Mapping[str, Any],
    wanted: Mapping[str, Any],
    *,
    project: str | None,
    mine: set[str],
    owners: Mapping[str, str],
) -> list[dict[str, Any]]:
    """One ``volume`` step (update) per volume whose ``owner`` is new, changed or gone.

    The owner lives in ``volume_owners``, not in the container entry, so the
    config hash of the container does not move and no container is recreated.
    ``bay up`` sets the owner on the box that runs the entry's ``container``.
    A change of only ``container`` is no step. Risk: ``safe`` when the owner
    is removed (Bay leaves the files as they are) or the volume is new (no
    container in ``current`` mounts it); ``destructive`` when a container in
    ``current`` mounts the volume already, because the deploy then changes
    the owner of every file in it.
    """
    raw_old, raw_new = current.get("volume_owners"), wanted.get("volume_owners")
    old_all: Mapping[str, Any] = raw_old if isinstance(raw_old, Mapping) else {}
    new_all: Mapping[str, Any] = raw_new if isinstance(raw_new, Mapping) else {}
    mounted: set[str] | None = None
    steps: list[dict[str, Any]] = []
    for name in sorted(set(old_all) | set(new_all)):
        old, new = old_all.get(name), new_all.get(name)
        old_owner = old.get("owner") if isinstance(old, Mapping) else None
        new_owner = new.get("owner") if isinstance(new, Mapping) else None
        if old_owner == new_owner:
            continue
        container = (new or old or {}).get("container")
        who = _owner_of(container, project=project, mine=mine, owners=owners)
        if new_owner is None:
            risk = "safe"
            reason = f"the owner of volume {name} is no longer set; Bay leaves the files as they are"
        else:
            if mounted is None:
                mounted = {v for e in _entries(current).values() for v in _named_volumes(e)}
            if name not in mounted:
                risk = "safe"
                reason = f"new volume {name} gets owner {new_owner}"
            else:
                risk = "destructive"
                reason = (
                    f"volume {name} gets owner {new_owner}; bay up changes the owner of every "
                    "file in it when its top directory has another owner; the file contents "
                    "stay; bay rollback does not change the owner back"
                )
        steps.append(
            _step(
                "volume",
                "update",
                risk,
                reason,
                container=str(container),
                resource=str(name),
                project=who,
            )
        )
    return steps


BACKUP_DISABLED_NOTE = "volume backups are compiled, but backup_enabled is false: no backup runs"


def backup_disabled_note(
    cx: Context, box_env: str | None, steps: Sequence[Mapping[str, Any]]
) -> str | None:
    """The plan note when the plan has a ``backup`` step but the box env has backups off.

    ``backup_enabled`` is read from the fleet's group_vars, the box env's
    files first, then ``all``; unset is the role default, false.
    """
    if box_env is None or not any(s.get("kind") == "backup" for s in steps):
        return None
    value = _group_var(cx, box_env, "backup_enabled")
    if value is None or not _truthy(value):
        return BACKUP_DISABLED_NOTE
    return None


def pitr_backup_disabled(
    cx: Context, box_env: str | None, wanted: Mapping[str, Any], names: Collection[str]
) -> str | None:
    """A blocker when a planned database has ``pitr`` but the box env runs no backups.

    Postgres would archive every WAL file into the spool, and only the backup
    role (``backup_enabled``) ships and empties it: the spool would fill the
    disk. The deploy refuses the same case (roles/deploy_stack/tasks/validate.yml).
    ``backup_enabled`` is read like :func:`backup_disabled_note` reads it.
    """
    if box_env is None:
        return None
    wanted_names = set(names)
    pitr = sorted(
        str(n)
        for n, acc in (wanted.get("accessories") or {}).items()
        if n in wanted_names
        and isinstance(acc, Mapping)
        and isinstance(acc.get("backup"), Mapping)
        and "pitr" in acc["backup"]
    )
    if not pitr:
        return None
    value = _group_var(cx, box_env, "backup_enabled")
    if value is not None and _truthy(value):
        return None
    return (
        f"{', '.join(pitr)} set pitr, but backup_enabled is not true for {box_env}: "
        "nothing would ship the WAL and the spool would fill the disk; set "
        f"backup_enabled: true in group_vars/{box_env} or group_vars/all, or remove pitr"
    )


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "on", "1")
    return bool(value)


def _group_var(cx: Context, box_env: str, key: str) -> Any:
    """``key`` from plain group_vars YAML: ``<box_env>`` first, then ``all``. None when unset.

    Read in Ansible's order (:mod:`bay_cli.boxvars`). A Jinja value is returned
    as it is written; a key set only in a vault file reads as unset.
    """
    return boxvars.group_var(cx.fleet_root, (box_env, "all"), key)[1]


# ── RUNNING ─────────────────────────────────────────────────────────────────


def running_slice(entries: list[dict[str, Any]], names: set[str]) -> dict[str, Any]:
    """This project's part of the receipts of one box env.

    ``receipt_sha256`` hashes only (box, name, image, config_hash) of this
    project's containers. Another project's deploy rewrites the receipt file
    but leaves this hash alone, so it does not make this project's plan stale.

    ``image`` is the reference the deploy asked for (the receipt's
    ``image_ref``; older receipts only have ``image``). The receipt's own
    ``image`` and ``commit`` move when a webhook build recreates a container
    (``python -m bay_reconcile.receipt stamp``); new code on a branch is not
    drift, so neither is read here. :func:`running_commits` reads them.
    """
    boxes: list[dict[str, Any]] = []
    rows: list[list[Any]] = []
    seen_receipt = False
    for entry in entries:
        receipt = entry.get("receipt")
        box: dict[str, Any] = {
            "box": entry.get("box"),
            "error": entry.get("error"),
            "containers": [],
        }
        if isinstance(receipt, Mapping):
            seen_receipt = True
            for c in receipt.get("containers") or []:
                if isinstance(c, Mapping) and c.get("name") in names:
                    row = {
                        "name": c.get("name"),
                        "image": c.get("image_ref") or c.get("image"),
                        "config_hash": c.get("config_hash"),
                    }
                    box["containers"].append(row)
                    rows.append([entry.get("box"), row["name"], row["image"], row["config_hash"]])
        boxes.append(box)
    digest = None
    if seen_receipt:
        canon = json.dumps(sorted(rows, key=lambda r: [str(x) for x in r]), sort_keys=True)
        digest = hashlib.sha256(canon.encode("utf-8")).hexdigest()
    return {"checked": True, "receipt_sha256": digest, "boxes": boxes}


def receipt_row_code(c: Mapping[str, Any], pin: str | None = None) -> tuple[str | None, str | None]:
    """``(commit12, source)`` of one receipt container row, or ``(None, None)``.

    The row's ``commit`` first, with its ``commit_source`` (``label`` when a
    receipt from before 2.5.0 has none). With no commit, the pinned commit
    still counts when its 12-character prefix is among the row's
    ``commit_tags`` (the own-repo commit tags of an image with no commit
    label, 2.5.0): a config-only push adds a second tag to the running image,
    so ``commit`` is null, but the image is still the pin's. Source ``tag``.
    """
    commit = c.get("commit")
    if commit:
        return str(commit)[:12], str(c.get("commit_source") or "label")
    tags = c.get("commit_tags")
    if pin and isinstance(tags, list) and str(pin)[:12] in tags:
        return str(pin)[:12], "tag"
    return None, None


def running_commits(
    entries: list[dict[str, Any]], names: set[str], pin: str | None = None
) -> dict[str, str | None]:
    """``{container: commit12 or None}`` for this project's containers, from the receipts.

    ``pin``: the pinned code commit; see :func:`receipt_row_code`.
    """
    out: dict[str, str | None] = {}
    for entry in entries:
        receipt = entry.get("receipt")
        if not isinstance(receipt, Mapping):
            continue
        for c in receipt.get("containers") or []:
            if isinstance(c, Mapping) and c.get("name") in names:
                out[str(c["name"])] = receipt_row_code(c, pin)[0]
    return out


def running_sources(
    entries: list[dict[str, Any]], names: set[str], pin: str | None = None
) -> dict[str, str | None]:
    """``{container: "label" | "tag" | None}``: where each receipt commit came from.

    ``label``: the image's commit label. ``tag``: the image's single own-repo
    commit tag, or the pin found among its ``commit_tags`` (the container has
    no commit label). None: no commit. A receipt from before 2.5.0 has no
    ``commit_source``; a commit there came from a label. Same row choice as
    :func:`running_commits`.
    """
    out: dict[str, str | None] = {}
    for entry in entries:
        receipt = entry.get("receipt")
        if not isinstance(receipt, Mapping):
            continue
        for c in receipt.get("containers") or []:
            if isinstance(c, Mapping) and c.get("name") in names:
                out[str(c["name"])] = receipt_row_code(c, pin)[1]
    return out


def unknown_code(
    entries: list[dict[str, Any]], names: set[str], pin: str | None = None
) -> list[tuple[str, str]]:
    """``(container, box)`` for each of ``names`` that a receipt lists with no commit.

    The box runs it, but its image has no commit label, not exactly one
    own-repo commit tag, and not the pin among its commit tags, so Bay cannot
    say which code runs there.
    """
    out: set[tuple[str, str]] = set()
    for entry in entries:
        receipt = entry.get("receipt")
        if not isinstance(receipt, Mapping):
            continue
        box = str(entry.get("box") or receipt.get("box") or "?")
        for c in receipt.get("containers") or []:
            if (
                isinstance(c, Mapping)
                and c.get("name") in names
                and c.get("action") != "remove"
                and receipt_row_code(c, pin)[0] is None
            ):
                out.add((str(c["name"]), box))
    return sorted(out)


def unknown_code_note(name: str, box: str, target: str | None, *, strict: bool = False) -> str:
    """The plan note for a build container whose running code is unknown.

    ``target``: the commit ``bay up`` will point ``:latest`` at, or None when
    it sends no code target (a project in the fleet, the adopt commit).
    ``strict``: the target is strict (``track = "pin"``). Then codepin stops
    the deploy when the image ``<repo>:<target12>`` is neither on the box nor
    pullable, and the running image cannot show that it already is the
    target. The plan reads only the receipt, not the box's images, so it
    cannot know which case holds: a note, not a block.
    """
    line = f"code of {name} on {box} is unknown (no commit label or tag)"
    if target and strict:
        line += (
            f"; up will stop unless {box} has or can pull an image tagged "
            f"{target[:12]} (track pin)"
        )
    elif target:
        line += f"; up will try to pin it to {target[:12]}"
    return line


#: ``(pin, running) -> "same" | "newer" | "older" | "unknown"``: where the
#: running commit stands against the pin. See :func:`code_order`.
CodeOrder = Callable[[str, str], str]


def code_order(repos: Sequence[Path], pin: str, running: str) -> str:
    """Where ``running`` stands against ``pin``, read in ``repos`` in order.

    ``repos`` is the checkout, then the fleet's repo cache (fetched before the
    plan, so it knows what a push deployed after the checkout was pulled).

    ``newer``: ``running`` descends from ``pin`` (a push deployed it after the
    pin). ``older``: ``pin`` descends from ``running`` (a held build, or the
    first deploy of new code). ``unknown``: no repo holds both commits, or the
    two are on different branches.
    """
    if pin.lower().startswith(running.lower()) or running.lower().startswith(pin.lower()):
        return "same"
    for repo in repos:
        forward = gitrepo.is_ancestor(repo, pin, running)
        if forward:
            return "newer"
        back = gitrepo.is_ancestor(repo, running, pin)
        if back:
            return "older"
        if forward is False and back is False:
            return "unknown"  # both known, on different branches
    return "unknown"


def _order_cache(proj: ProjectRef) -> list[Path]:
    """The fleet's repo cache of ``proj``, fetched once; empty when it is the checkout.

    A checkout may be stale: a push deployed a commit it never fetched. So the
    cache is asked when the checkout cannot order two commits.
    """
    if proj.in_fleet or not proj.repo:
        return []
    if proj.order_cache is None:
        path, _ = reposource.ensure_cache(
            proj.cx.fleet_root, proj.repo, fetch=proj.source != "cache"
        )
        same = path is not None and path.resolve() == proj.checkout.resolve()
        proj.order_cache = [path] if path is not None and not same else []
    return proj.order_cache


def _code_orderer(proj: ProjectRef) -> CodeOrder:
    """:func:`code_order` for ``proj``: the checkout first, then the repo cache."""

    def order(pin: str, running: str) -> str:
        where = code_order([proj.checkout], pin, running)
        if where != "unknown":
            return where
        cache = _order_cache(proj)
        return code_order(cache, pin, running) if cache else where

    return order


def descends(proj: ProjectRef, older: str, newer: str) -> bool | None:
    """Is ``newer`` a descendant of ``older`` (or the same commit)? None: Bay cannot tell.

    Unlike :func:`code_order` it keeps two answers apart: two commits on
    different branches (False) and a commit that no repo holds (None).
    """
    answer = gitrepo.is_ancestor(proj.checkout, older, newer)
    if answer is None:
        for repo in _order_cache(proj):
            answer = gitrepo.is_ancestor(repo, older, newer)
    return answer


def pin_order(
    proj: ProjectRef, env: str, pinned: str | None, wanted: str | None
) -> tuple[list[dict[str, Any]], list[str]]:
    """``(steps, notes)``: a ``destructive`` step when WANTED is not newer than PINNED.

    A stale checkout, an old ``--at`` or a rewritten history would move the
    config and the code of the project back. ``bay rollback`` is the verb for
    that, so ``bay up`` needs an approval. A project in the fleet compares the
    last commits that touched its folder. A note and no step when no repo holds
    both commits.
    """
    if not pinned or not wanted:
        return [], []
    if proj.in_fleet:
        pinned = gitrepo.last_change(proj.checkout, proj.scope_spec, pinned) or pinned
    if wanted.startswith(pinned):
        return [], []
    old, new = pinned[:12], wanted[:12]
    forward = descends(proj, pinned, wanted)
    if forward is None:
        return [], [
            f"Bay cannot tell whether WANTED {new} is newer than the pinned commit {old}: "
            "no repo it reads holds both"
        ]
    if forward:
        return [], []
    how = (
        "is older than"
        if descends(proj, wanted, pinned)
        else "is on another branch than, or a rewrite of,"
    )
    return [
        _step(
            "image",
            "update",
            "destructive",
            f"WANTED {new} {how} the pinned commit {old}: bay up moves the config and the code "
            f"of {proj.name} back. Pull the checkout to deploy the newest commit; to go back on "
            f"purpose, use bay rollback {env} --project {proj.name}",
            resource=f"{old} -> {new}",
            project=proj.name,
        )
    ], []


#: In the reason of the step that ``--force-code`` makes, and of no other step:
#: :func:`saved_force_code` finds the flag of a saved plan by it.
FORCE_CODE_WORDS = "--force-code moves the code to"


@dataclass
class CodeStatus:
    """What :func:`code_status` found: plan steps, notes, blockers and kept containers."""

    steps: list[dict[str, Any]] = field(default_factory=list)
    info: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    #: Branch mode: build containers whose running code is newer than the pin.
    #: ``bay up`` applies the config and leaves their ``:latest`` alone.
    keep: list[str] = field(default_factory=list)


def no_input_change_containers(
    proj: ProjectRef,
    compiled_data: Mapping[str, Any],
    doc: Mapping[str, Any] | None,
    wanted_commit: str | None,
    running_commits_map: Mapping[str, str | None],
) -> set[str]:
    """Build containers whose running commit -> wanted commit touched no build input.

    Uses ``bay_reconcile.pushinputs`` with the same rules as the webhook
    receiver and ``rebuild.sh`` (``build.paths.include``, ``exclude``, or a
    narrower ``context``). Only returns a container when path filtering or a
    narrower context is configured, ``git diff --name-only --no-renames``
    succeeds, and neither build inputs nor ``bay.toml`` / mounted files changed.
    """
    if proj.in_fleet or not wanted_commit or not running_commits_map:
        return set()
    from bay_cli.compiler import _repo_mount_paths
    from bay_reconcile import pushinputs

    repo = proj.checkout
    wanted_full = gitrepo.resolve_commit(repo, wanted_commit)
    if wanted_full is None and proj.repo:
        found = reposource.find_commit(proj.cx.fleet_root, proj.repo, wanted_commit, cwd=proj.cwd)
        if found.path and found.commit:
            repo, wanted_full = found.path, found.commit
    if wanted_full is None:
        return set()

    own_files = {proj.toml_path}
    if isinstance(doc, Mapping):
        own_files.update(_repo_mount_paths(dict(doc), proj.toml_path))

    services = compiled_data.get("services") or {}
    accessories = compiled_data.get("accessories") or {}
    diff_cache: dict[str, list[str] | None] = {}
    unchanged: set[str] = set()

    for name, running in running_commits_map.items():
        if not running or running == wanted_full[:12]:
            continue
        entry = services.get(name) or accessories.get(name)
        if not isinstance(entry, Mapping):
            continue
        build = entry.get("build")
        if not isinstance(build, Mapping):
            continue
        paths = build.get("paths") if isinstance(build.get("paths"), Mapping) else {}
        include = list(paths.get("include") or [])
        exclude = list(paths.get("exclude") or [])
        context = pushinputs.clean_dir(str(build.get("context") or ""))
        dockerfile = str(build.get("dockerfile") or "")
        if not include and not exclude and not context:
            continue
        if running not in diff_cache:
            run_full = gitrepo.resolve_commit(repo, running)
            if run_full is None or gitrepo.is_ancestor(repo, run_full, wanted_full) is not True:
                diff_cache[running] = None
            else:
                out = gitrepo._out(
                    repo,
                    "-c",
                    "core.quotepath=off",
                    "diff",
                    "--name-only",
                    "--no-renames",
                    f"{run_full}..{wanted_full}",
                )
                diff_cache[running] = (
                    [line for line in out.splitlines() if line] if out is not None else None
                )
        changed = diff_cache[running]
        if changed is None:
            continue
        if any(
            f in own_files
            or any(f.startswith(m.rstrip("/") + "/") for m in own_files if m.endswith("/"))
            for f in changed
        ):
            continue
        try:
            hits = pushinputs.input_files(
                changed,
                include=include,
                exclude=exclude,
                context=context,
                dockerfile=dockerfile,
            )
        except (pushinputs.PatternError, re.error):
            continue
        if not hits:
            unchanged.add(name)
    return unchanged


def code_status(
    commits: Mapping[str, str | None],
    *,
    project: str,
    track: str,
    in_fleet: bool,
    pinned_commit: str | None,
    wanted_commit: str | None,
    frozen: Mapping[str, Any] | None = None,
    order: CodeOrder | None = None,
    force_code: bool = False,
    no_input_change: Collection[str] = (),
    forward: Callable[[str, str], bool | None] | None = None,
) -> CodeStatus:
    """Code against config.

    * ``track = "branch"``: a push deploys new code under the pinned config,
      so a receipt commit that differs from the pin is expected, not drift.
      One info line: ``code at <commit>, config pinned at <commit>``, plus
      ``, WANTED <commit>`` when WANTED is not the running code.
      ``bay up`` moves code only forward (``order`` given, app-repo project):

      - running newer than the commit ``bay up`` pins: keep it (``keep``);
        ``bay up`` applies the config only;
      - running older: a step ``image``, risk safe (a held build, or a build
        not deployed yet); ``bay up`` moves ``:latest`` to the pin;
      - the same: no step; ``bay up`` still points ``:latest`` at the pin;
      - order unknown: a blocker, ``cannot order <pin> and <running>``, or
        with ``force_code`` a step ``image`` of risk destructive.
    * ``track = "pin"`` (bay.toml in the app repo): the code must be the
      commit ``bay up`` pins, backwards included. A container that runs
      another commit is a step ``image``: risk safe, but destructive when
      ``forward(running, wanted)`` (:func:`descends`) says that the box runs code
      that the pinned commit does not hold.
    * ``frozen`` (the env record, when ``bay rollback`` froze it): one info
      line that says pushes do not deploy.
    """
    out = CodeStatus()
    steps, info = out.steps, out.info
    if frozen and frozen.get("frozen"):
        at = str(frozen.get("frozen_commit") or "")[:12] or "unknown"
        info.append(
            f"frozen by bay rollback at {at}: a push builds but does not deploy, until a "
            "bay up to a newer commit"
        )
    known = {name: c for name, c in commits.items() if c}
    if track == "pin" and not in_fleet and wanted_commit:
        target = wanted_commit[:12]
        for name in sorted(known):
            if known[name] == target:
                continue
            holds = forward(known[name], wanted_commit) if forward is not None else True
            back = holds is False
            if holds is None:
                info.append(
                    f"Bay cannot tell whether {target} holds the code {known[name]} that {name} "
                    "runs: no repo it reads holds both"
                )
            steps.append(
                _step(
                    "image",
                    "update",
                    "destructive" if back else "safe",
                    f"the box runs code {known[name]}; bay up deploys {target} "
                    '(track = "pin")'
                    + (f", and {target} does not hold that code: it goes back" if back else ""),
                    container=name,
                    project=project,
                    source="box",
                )
            )
        return out
    if order is not None and not in_fleet and wanted_commit:
        target = wanted_commit[:12]
        for name in sorted(known):
            where = order(wanted_commit, known[name])
            if where == "newer":
                out.keep.append(name)
            elif where == "older":
                if name in no_input_change:
                    info.append(
                        f"{name}: no build input changed between {known[name]} and {target} "
                        "(running image stays)"
                    )
                    continue
                # bay up points :latest at the WANTED image (_code_targets), so
                # the plan says so: a held build, or a build not deployed yet.
                steps.append(
                    _step(
                        "image",
                        "update",
                        "safe",
                        f"the box runs code {known[name]}; bay up deploys {target} (a held "
                        f"build, or a build not deployed yet); with no image for {target} on "
                        "the box, :latest stays",
                        container=name,
                        project=project,
                        source="box",
                    )
                )
            elif where == "unknown":
                problem = f"cannot order {target} and {known[name]}"
                if not force_code:
                    out.blockers.append(f"{problem}; fetch the repo or pass --force-code")
                    continue
                steps.append(
                    _step(
                        "image",
                        "update",
                        "destructive",
                        f"{problem}; {FORCE_CODE_WORDS} {target}, which may be "
                        "older than what runs",
                        container=name,
                        project=project,
                        source="box",
                    )
                )
    if out.keep:
        # bay up keeps this code and pins the config at WANTED.
        kept = sorted({known[name] for name in out.keep})
        info.append(f"code at {', '.join(kept)}, config pinned at {str(wanted_commit)[:12]}")
        return out
    pinned = (pinned_commit or "")[:12]
    running = sorted(set(known.values()))
    if pinned and running and running != [pinned]:
        line = f"code at {', '.join(running)}, config pinned at {pinned}"
        wanted = (wanted_commit or "")[:12]
        # An in-fleet pin is a fleet commit, never a code commit.
        if wanted and not in_fleet and running != [wanted]:
            # The held commit: what bay up deploys, not only what runs.
            line += f", WANTED {wanted}"
        info.append(line)
    return out


def running_code(
    entries: list[dict[str, Any]], names: set[str], pin: str | None = None
) -> dict[str, dict[str, str | None]]:
    """``{container: {"commit": commit12 or None, "image": image or None}}`` from the receipts.

    ``image`` is what the container runs (the receipt's ``image``, which a
    webhook stamp moves), not the reference the deploy asked for. A container
    on several boxes keeps the first row that names a commit. ``pin``: see
    :func:`receipt_row_code`.
    """
    out: dict[str, dict[str, str | None]] = {}
    for entry in entries:
        receipt = entry.get("receipt")
        if not isinstance(receipt, Mapping):
            continue
        for c in receipt.get("containers") or []:
            if not isinstance(c, Mapping) or c.get("name") not in names:
                continue
            name = str(c["name"])
            if name in out and out[name]["commit"]:
                continue
            image = c.get("image")
            out[name] = {
                "commit": receipt_row_code(c, pin)[0],
                "image": str(image) if image else None,
            }
    return out


def running_rows(
    entries: list[dict[str, Any]], names: Collection[str], pin: str | None = None
) -> dict[str, list[str]]:
    """``{container: [commit12, ...]}``: every commit the receipts name, per container.

    Unlike :func:`running_commits`, a container on several boxes keeps one
    commit per box (sorted, no duplicates). A row with no commit adds nothing.
    """
    found: dict[str, set[str]] = {}
    for entry in entries:
        receipt = entry.get("receipt")
        if not isinstance(receipt, Mapping):
            continue
        for c in receipt.get("containers") or []:
            if isinstance(c, Mapping) and c.get("name") in names and c.get("action") != "remove":
                commit = receipt_row_code(c, pin)[0]
                if commit:
                    found.setdefault(str(c["name"]), set()).add(commit)
    return {name: sorted(commits) for name, commits in found.items()}


def rollback_pushed_steps(
    *,
    project: str,
    env: str,
    in_fleet: bool,
    pinned_commit: str | None,
    targets: Mapping[str, str],
    running: Mapping[str, Sequence[str]],
) -> list[dict[str, Any]]:
    """The destructive ``image`` steps of a plain ``bay rollback`` (2.28.0).

    ``targets`` is ``{container: commit}``: where the lock's
    ``previous.containers`` sends each build container. ``running`` is what the
    receipt says (:func:`running_rows`). A container whose code is unknown
    (no commit in the receipt) has no entry, so it gets no step.

    The rollback would move a container away from code that no ``bay up``
    deployed when its running commit R is

    * a project whose bay.toml lives in the app repo: neither the pinned
      commit nor the target T;
    * a project in the fleet (its pin is a fleet commit, ``bay up`` passes no
      code target): not T.

    A push deployed that code, and the lock does not know it.
    """
    pinned = (pinned_commit or "")[:12]
    steps: list[dict[str, Any]] = []
    for name in sorted(targets):
        target = str(targets[name])[:12]
        pushed = [
            r
            for r in running.get(name, ())
            if r != target and (in_fleet or r != pinned)
        ]
        if not pushed:
            continue
        steps.append(
            _step(
                "image",
                "update",
                "destructive",
                f"the box runs {', '.join(pushed)}, which a push deployed after the last "
                f"bay up; this rollback moves the code back to {target}; to undo only the "
                f"last push run bay rollback {env} --project {project} --to <commit>",
                container=name,
                project=project,
                source="box",
            )
        )
    return steps


def running_detail(entries: list[dict[str, Any]], names: set[str]) -> list[dict[str, Any]]:
    """For ``bay show``: per box the receipt result, time and this project's containers.

    Each container keeps ``commit`` (the code it runs, or None) and
    ``commit_source`` (``label``, ``tag``, or None), so ``bay show`` can name
    the running code.
    """
    out: list[dict[str, Any]] = []
    for entry in entries:
        receipt = entry.get("receipt") if isinstance(entry.get("receipt"), Mapping) else None
        out.append(
            {
                "box": entry.get("box"),
                "error": entry.get("error"),
                "result": receipt.get("result") if receipt else None,
                "deployed_at": receipt.get("deployed_at") if receipt else None,
                "fleet_commit": receipt.get("fleet_commit") if receipt else None,
                "containers": [
                    {
                        k: c.get(k)
                        for k in ("name", "image", "commit", "commit_source", "action", "healthy")
                    }
                    for c in (receipt.get("containers") or [] if receipt else [])
                    if isinstance(c, Mapping) and c.get("name") in names
                ],
            }
        )
    return out


def _running_names(slice_: Mapping[str, Any]) -> set[str] | None:
    if not slice_.get("checked") or slice_.get("receipt_sha256") is None:
        return None
    if any(b.get("error") for b in slice_.get("boxes", [])):
        return None
    return {c["name"] for b in slice_["boxes"] for c in b["containers"]}


def default_receipt_reader(
    cx: Context, box_env: str, *, hosts: Sequence[str] | None = None
) -> list[dict[str, Any]]:
    from bay_cli.receipts import fetch_receipts

    return fetch_receipts(cx, box_env, hosts=hosts)


def default_box_check(
    cx: Context,
    box_env: str,
    services_file: Path,
    *,
    config_files_root: Path | None = None,
    hosts: Sequence[str] | None = None,
) -> list[dict[str, Any]] | None:
    """Today's deploy, in check mode, with the plan-only switch, against the compiled file.

    ``-e @file`` puts the compiled services, accessories and webhook above
    the fleet's own file, so the box is asked about WANTED, not PINNED.

    Check mode writes nothing live. Each box renders its env files into a
    scratch directory and plans against those
    (``roles/deploy_stack/tasks/env_scratch.yml``), so a container whose env
    file bytes change is predicted as a recreate, reason ``env_file``.

    Each box writes its plan-only JSON into a temporary directory on this
    machine (``bay_reconciler_plan_report_dir``, see
    ``roles/container_lifecycle/tasks/reconcile.yml``). The directory comes
    from ``tempfile.mkdtemp``, so it is outside every working tree, and it is
    removed when the reports are read. The real-run hand-off goes to its own
    temp dir too (``bay_reconciler_report_dir``), never to
    ``<framework>/.reconcile-report/``.

    ``config_files_root`` is the ``files/`` of the plan's scratch fleet; the
    check mode run copies config files from there, as ``bay up`` will.

    ``hosts`` limits the check to the hosts of the plan's scope
    (:func:`bay_cli.scope.limit_args`), as ``bay up`` will limit the deploy.
    """
    from bay_cli.commands.ops import _run_playbook
    from bay_cli.healthcheck import new_report_dir, report_dir_vars

    tmp = tempfile.mkdtemp(prefix="bay-box-plan-")
    real_reports = new_report_dir()
    try:
        _run_playbook(
            cx,
            "deploy",
            box_env,
            "deploy_stack",
            [
                "-e",
                f"@{services_file}",
                "-e",
                "bay_reconciler_plan_only=true",
                "-e",
                json.dumps({"bay_reconciler_plan_report_dir": tmp}),
                "-e",
                "_rig_mode=true",
                "-e",
                "_rig_write=false",
                *report_dir_vars(real_reports),
                *config_files_vars(config_files_root),
                *(scopemod.limit_args(hosts) if hosts else []),
                "--check",
            ],
        )
        return read_box_predictions(Path(tmp))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(real_reports, ignore_errors=True)


def config_files_vars(root: Path | None) -> list[str]:
    """``-e`` arguments that point the deploy's config file copy at ``root``."""
    if root is None:
        return []
    return ["-e", json.dumps({"bay_config_files_root": str(root)})]


def read_box_predictions(directory: Path) -> list[dict[str, Any]]:
    """``[{"box", "report", "error"}]`` from the per-box plan-only files in ``directory``."""
    out: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        try:
            report = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            out.append({"box": path.stem, "report": None, "error": f"unreadable: {exc}"})
            continue
        if not isinstance(report, dict):
            out.append({"box": path.stem, "report": None, "error": "not a JSON object"})
            continue
        out.append({"box": path.stem, "report": report, "error": None})
    return out


#: Box actions that change a container. ``noop`` is left out of the steps.
_BOX_RISK = {"create": "safe", "start": "safe", "recreate": "safe", "remove": "destructive"}


def box_prediction(entries: list[dict[str, Any]] | None) -> dict[str, Any]:
    """The plan's ``box_prediction``: every container each box reported."""
    containers: list[dict[str, Any]] = []
    errors: list[str] = []
    for entry in entries or []:
        box = str(entry.get("box"))
        report = entry.get("report")
        if entry.get("error") or not isinstance(report, Mapping):
            errors.append(f"box {box}: {entry.get('error') or 'no report'}")
            continue
        listed = report.get("containers")
        if not isinstance(listed, list):
            errors.append(
                f"box {box}: the report lists no containers (the box runs an older Bay)"
            )
            continue
        for c in listed:
            if not isinstance(c, Mapping) or not c.get("name"):
                continue
            containers.append(
                {
                    "box": box,
                    "name": str(c["name"]),
                    "action": str(c.get("action") or "noop"),
                    "reasons": [str(r) for r in c.get("reasons") or []],
                }
            )
    containers.sort(key=lambda c: (c["box"], c["name"]))
    return {"checked": bool(containers) and not errors, "containers": containers, "errors": errors}


def box_steps(
    prediction: Mapping[str, Any],
    explained: set[str],
    *,
    project: str | None,
    mine: set[str],
    owners: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Steps for what the box will change that the compile diff does not explain.

    A container the compile diff already has a step for is left alone: the
    diff names the cause. Everything else the box predicts (a recreate after
    an env file or image change, a missing container, an orphan removal) is a
    step with ``source: box``. Risk: remove is destructive, the rest is safe.
    """
    steps: list[dict[str, Any]] = []
    for c in prediction.get("containers") or []:
        risk = _BOX_RISK.get(c["action"])
        if risk is None or c["name"] in explained:
            continue
        why = "; ".join(c["reasons"]) or "no reason given"
        steps.append(
            _step(
                "container",
                c["action"],
                risk,
                f"box {c['box']} predicts {c['action']}: {why}",
                container=c["name"],
                project=project if c["name"] in mine else (owners or {}).get(c["name"]),
                source="box",
            )
        )
    return steps


# ── Box move ────────────────────────────────────────────────────────────────


#: ``--data`` values. ``move`` is named so it can be refused with a reason.
DATA_KEEP = "keep"
DATA_MOVE = "move"
DATA_MOVE_REFUSED = (
    "--data move is deferred: Bay does not copy volumes or databases between boxes yet; "
    "see docs/plan.md"
)


def check_data_mode(data: str | None) -> None:
    """Refuse ``--data move`` (deferred) and any value but ``keep``."""
    if data is None or data == DATA_KEEP:
        return
    if data == DATA_MOVE:
        raise BayError(DATA_MOVE_REFUSED, hint="Pass --data keep, or keep the box.")
    raise BayError(f"--data {data} is not known", hint="The only value today is --data keep.")


def _data_of(names: set[str], *datas: Mapping[str, Any]) -> tuple[list[str], list[dict[str, str]]]:
    """Named volumes and databases of the containers ``names`` in the services files."""
    volumes: set[str] = set()
    databases: dict[str, str] = {}
    for data in datas:
        entries = _entries(data)
        for name in names:
            entry = entries.get(name)
            if not entry:
                continue
            volumes |= set(_named_volumes(entry))
            db = entry.get("database")
            if isinstance(db, Mapping) and db.get("name"):
                databases[str(db["name"])] = str(db.get("accessory") or "")
    return sorted(volumes), [{"name": k, "resource": v} for k, v in sorted(databases.items())]


def move_record(
    fleet: Mapping[str, Any],
    project: str,
    env: str,
    pinned: str | None,
    wanted: str | None,
    names: set[str],
    *datas: Mapping[str, Any],
    data: str | None = None,
) -> dict[str, Any] | None:
    """The plan's record of a box move, or None when WANTED and PINNED box agree.

    PINNED is the lock's box (None before the first ``bay up``: then there is
    nothing to move). The risk is ``destructive`` when the project's
    containers mount a named volume or use a database, else ``shared``.
    """
    if not pinned or not wanted or pinned == wanted:
        return None
    volumes, databases = _data_of(names, *datas)
    return {
        "project": project,
        "env": env,
        "from": pinned,
        "to": wanted,
        "from_box_env": box_and_env(fleet, pinned)[1],
        "to_box_env": box_and_env(fleet, wanted)[1],
        "containers": sorted(n for n in names if any(n in _entries(d) for d in datas)),
        "volumes": volumes,
        "databases": databases,
        "risk": "destructive" if volumes or databases else "shared",
        "data": data,
    }


def stack_name(cx: Context, box_env: str | None) -> str:
    """The stack name on the boxes of ``box_env``: the prefix of every Docker volume.

    The deploy names a volume ``<stack_name>_<volume>`` (``bay_prefix_volumes``).
    ``stack_name`` comes from ``group_vars/<box_env>/`` when set there, else
    ``group_vars/all/``, else ``bay`` (the templates' default). Read in Ansible's
    order (:mod:`bay_cli.boxvars`); a secrets file is never opened.
    """

    def skip(path: Path) -> bool:
        return path.name.startswith(("secrets", "vault")) or path.name == "services.yml"

    for env in ([box_env] if box_env else []) + ["all"]:
        _, value, _ = boxvars.group_var(cx.fleet_root, (env,), "stack_name", skip=skip)
        if isinstance(value, str):
            return value
    return "bay"


def _volume_names(move: Mapping[str, Any], stack: str | None) -> list[str]:
    """The move's volumes as Docker names on the box: ``<stack>_<volume>``."""
    return [f"{stack}_{v}" if stack else str(v) for v in move["volumes"]]


def _left_behind(move: Mapping[str, Any], stack: str | None = None) -> str:
    parts = []
    if move["volumes"]:
        parts.append("volumes " + ", ".join(_volume_names(move, stack)))
    if move["databases"]:
        parts.append("database " + ", ".join(d["name"] for d in move["databases"]))
    return " and ".join(parts)


def move_steps(move: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The ``move`` step, then per container a remove on the old box and a create on the new."""
    a, b, who, risk = move["from"], move["to"], move["project"], move["risk"]
    left = _left_behind(move)
    reason = f"{who} moves from box {a} to box {b}"
    reason += (
        f"; {left} stay on box {a}, and the new box starts empty"
        if left
        else "; it has no volume and no database"
    )
    steps = [_step("move", "move", risk, reason, resource=f"{a} -> {b}", project=who)]
    for name in move["containers"]:
        steps.append(
            _step(
                "container",
                "remove",
                risk,
                f"moves to box {b}; the container on box {a} is removed"
                + (f"; {left} stay on box {a}" if left else ""),
                container=name,
                project=who,
            )
        )
        steps.append(
            _step(
                "container",
                "create",
                "safe",
                f"starts on box {b}" + ("; its volumes and database start empty" if left else ""),
                container=name,
                project=who,
            )
        )
    return steps


def move_blocker(move: Mapping[str, Any]) -> str | None:
    """A destructive move is blocked until ``--data keep``."""
    if move["risk"] != "destructive" or move.get("data") == DATA_KEEP:
        return None
    return (
        f"{move['project']} moves from box {move['from']} to box {move['to']}, and its data "
        f"does not move with it: {_left_behind(move)}. Pass --data keep to start empty on "
        f"box {move['to']} and leave the data untouched on box {move['from']}, or set "
        f"deploy.{move['env']}.box back to {move['from']}"
    )


def move_notes(move: Mapping[str, Any], stack: str | None = None) -> list[str]:
    """With ``--data keep``: what stays on the old box, and how to remove it later by hand.

    ``stack`` is the stack name of the old box (:func:`stack_name`): the
    volumes are named as Docker knows them there, ``<stack>_<volume>``.
    """
    if move.get("data") != DATA_KEEP or move["risk"] != "destructive":
        return []
    out = [
        f"after the move, {_left_behind(move, stack)} of {move['project']} stay on box "
        f"{move['from']}; Bay never removes them"
    ]
    if move["volumes"]:
        out.append(
            f"to remove them later on box {move['from']}: docker volume rm "
            + " ".join(_volume_names(move, stack))
        )
    for db in move["databases"]:
        out.append(
            f"to remove it later on box {move['from']}: DROP DATABASE {db['name']}; "
            f"(in resource {db['resource']})"
        )
    return out


# ── Plan ────────────────────────────────────────────────────────────────────


@dataclass
class PlanOptions:
    env: str | None = None
    at: str | None = None
    read_running: bool = True
    box_check: bool = False
    allow_unsupported: bool = False
    cwd_repo: Path | None = None
    #: ``--data``: ``keep`` lets a box move with data start empty on the new
    #: box and leave the data on the old one (:func:`move_blocker`).
    data: str | None = None
    #: Branch mode: allow ``bay up`` to move code it cannot order against the
    #: pin (a destructive ``image`` step). See :func:`code_status`.
    force_code: bool = False
    #: Branch mode: order running code against the pin. ``bay rollback`` turns
    #: it off: it moves code backwards on purpose.
    code_order: bool = True
    #: Plain ``bay rollback`` only (2.28.0): ``{container: commit}``, the code the
    #: lock's ``previous.containers`` names. The plan adds a destructive ``image``
    #: step for a container whose running code no ``bay up`` deployed
    #: (:func:`rollback_pushed_steps`). None for every other verb.
    rollback_code: Mapping[str, str] | None = None
    #: ``--all-boxes``: a one-project run deploys every box of the box env, as
    #: before 2.13 (no scope, :mod:`bay_cli.scope`).
    all_boxes: bool = False


# ``notes`` is text for the reader (a missing --remote hint, the directory the
# command ran in). It never changes what a deploy does, so it is not hashed.
_UNHASHED = (
    "plan_id",
    "plan_sha256",
    "created_at",
    "verdict",
    "exit_code",
    "approval",
    "stale",
    "notes",
    # Since 2.12: what the run did to the fleet checkout, not a plan input.
    "fleet_sync",
    "reason",
    # Since 2.12: who else deploys the box env now, and what this run skipped.
    "run_blockers",
    "holder",
    "took_over",
    "allowed_dirty",
    "dirty_owned",
    # Since 2.16: the fleet's Bay version floor (bay.compat.json) against this machine.
    "bay_compat",
    "allowed_older_bay",
)


def body_sha256(plan: Mapping[str, Any]) -> str:
    """The hash of the plan inputs. The run blockers (:func:`add_run_blockers`) are left out:
    a claim of another machine or a stray file says nothing about what the plan does."""
    body = {k: v for k, v in plan.items() if k not in _UNHASHED}
    run_messages = {str(b.get("message")) for b in plan.get("run_blockers") or []}
    if isinstance(plan.get("dirty_owned"), Mapping):
        run_messages.add(str(plan["dirty_owned"].get("message")))
    if isinstance(plan.get("bay_compat"), Mapping) and plan["bay_compat"].get("message"):
        run_messages.add(str(plan["bay_compat"]["message"]))
    if run_messages and isinstance(body.get("blockers"), list):
        body["blockers"] = [b for b in body["blockers"] if b not in run_messages]
    canon = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class _FleetState:
    is_git: bool
    head: str | None
    dirty: bool | None
    behind: bool | None
    blockers: list[str]
    #: Why the fleet blocks the plan (:mod:`bay_cli.fleetsync` reasons), or None.
    reason: str | None = None
    #: Uncommitted paths (:func:`bay_cli.fleetsync.dirty_paths`): the ``dirty`` run blocker.
    dirty_paths: list[str] = field(default_factory=list)


def _fleet_state(cx: Context) -> _FleetState:
    """The fleet against its remote. ``bay plan`` and ``bay up`` fast-forward first
    (:func:`bay_cli.fleetsync.pull_if_behind`), so ``behind`` here means that pull
    did not run: the run lock was busy, or the fleet is a folder of a bigger repo."""
    from bay_cli import fleetsync

    is_git = gitrepo.is_repo(cx.fleet_root)
    head = gitrepo.head(cx.fleet_root) if is_git else None
    dirty = gitrepo.dirty(cx.fleet_root, exclude=(PLANS_DIR,)) if is_git else None
    behind: bool | None = None
    blockers: list[str] = []
    reason: str | None = None
    if not is_git or head is None:
        blockers.append(f"the fleet {cx.fleet_root} is not a git repo with a commit")
        return _FleetState(is_git, head, dirty, behind, blockers)
    st = fleetsync.state(cx.fleet_root)
    if st.no_remote:
        behind = False
    elif st.unreachable:
        blockers.append(f"cannot fetch the fleet remote: {st.unreachable}")
        reason = fleetsync.REASON_UNREACHABLE
    elif st.upstream is None:
        blockers.append(
            "the fleet branch tracks no remote branch; set one with git branch -u"
        )
        reason = fleetsync.REASON_NO_UPSTREAM
    elif st.diverged:
        behind = True
        blockers.append(fleetsync.diverged_message(st))
        reason = fleetsync.REASON_DIVERGED
    else:
        behind = st.behind > 0
        if behind:
            blockers.append("the fleet repo is behind its remote; pull it first")
    return _FleetState(is_git, head, dirty, behind, blockers, reason, list(st.dirty_paths))


def _env_names(proj: ProjectRef, docs: list[dict[str, Any] | None]) -> dict[str, dict[str, str]]:
    names_by_env: dict[str, dict[str, str]] = {}
    for doc in docs:
        if doc:
            for e, names in project_containers(proj.name, doc, proj.lock, proj.primary_env).items():
                names_by_env.setdefault(e, {}).update(names)
    return names_by_env


def _check_wanted_doc(
    proj: ProjectRef,
    wanted: Wanted,
    env: str,
    blockers: list[str],
    fleet_doc: Mapping[str, Any],
) -> None:
    if wanted.doc is None:
        return
    from bay_cli import bay_toml

    # The fleet [defaults] count: a logs_max_size is fine when only the fleet sets logs.
    defaults = dict(fleet_doc.get("defaults") or {})
    for v in bay_toml.validate(wanted.doc, fleet_defaults=defaults):
        blockers.append(f"{proj.toml_path}: {v}")
    if wanted.doc.get("name") != proj.name:
        blockers.append(
            f"{proj.toml_path}: name is {wanted.doc.get('name')}, "
            f"but the fleet knows the project as {proj.name}"
        )
    if env not in (wanted.doc.get("deploy") or {}):
        blockers.append(f"{proj.toml_path} has no [deploy.{env}]")


@dataclass
class _Placement:
    """Where one project of a plan deploys, and whether that is a box move."""

    box: str | None
    box_env: str | None
    #: ``(from, to)`` when the WANTED box differs from the PINNED box.
    move: tuple[str, str] | None = None


def _placement(
    proj: ProjectRef, env: str, doc: Mapping[str, Any] | None, blockers: list[str], label: str = ""
) -> _Placement:
    """The box a plan deploys ``proj`` to: the WANTED box when it differs from the pin."""
    box, box_env = resolve_box(proj, env, doc)
    move = None
    if doc is not None and env in (doc.get("deploy") or {}):
        to_box, from_box = wanted_box(proj.fleet, doc, env), pinned_box(proj.lock, env)
        if from_box and to_box and from_box != to_box:
            if box_and_env(proj.fleet, to_box)[1] is None:
                blockers.append(f"{label}box {to_box} is not in bay.fleet.toml [boxes]")
            else:
                box, box_env = box_and_env(proj.fleet, to_box)
                move = (from_box, to_box)
    if box_env is None:
        blockers.append(f"{label}box {box} is not in bay.fleet.toml [boxes]")
    return _Placement(box, box_env, move)


@dataclass
class _Diff:
    steps: list[dict[str, Any]] = field(default_factory=list)
    unsupported: list[str] = field(default_factory=list)
    missing: list[dict[str, Any]] = field(default_factory=list)
    box_checked: bool = False
    prediction: dict[str, Any] = field(
        default_factory=lambda: {"checked": False, "containers": [], "errors": []}
    )
    wanted_data: dict[str, Any] = field(default_factory=dict)
    #: The digest of the compiled services file (its body), or None: no compile.
    services_sha256: str | None = None
    #: The scope of a one-project plan (:mod:`bay_cli.scope`), set before the box check.
    scope: scopemod.Result | None = None


#: ``(compiled wanted data or None, steps) -> scope``: the plan's scope, from the compile.
ScopeOf = Callable[[Mapping[str, Any] | None, list[dict[str, Any]]], scopemod.Result]


def _compile_and_diff(
    cx: Context,
    opts: PlanOptions,
    *,
    pins: Mapping[str, str],
    boxes: Mapping[str, Mapping[str, str]],
    cwd: Path | None,
    current: Mapping[str, Any],
    project: str | None,
    mine: set[str],
    names: set[str],
    resources: set[str],
    box_env: str | None,
    running: Mapping[str, Any],
    blockers: list[str],
    notes: list[str],
    check_box: BoxCheck | None,
    fleet_doc: Mapping[str, Any],
    receipt_entries: Sequence[Mapping[str, Any]] = (),
    scope_of: ScopeOf | None = None,
    keep_compiled: CompiledCache | None = None,
) -> _Diff:
    """Compile the fleet copy, diff it against PINNED, check secrets and (``--remote``) the box.

    ``names`` are the containers of the planned project(s) in the env.
    ``receipt_entries`` are the receipts of ``box_env``, for :func:`catch_up_steps`.
    ``scope_of`` (a one-project plan) computes the scope from the compile
    before the box check, so the check runs on the hosts ``bay up`` deploys.
    """
    from bay_cli import compiler, secrets_check

    out = _Diff()
    with ExitStack() as local_stack:
        target_stack = keep_compiled.stack if keep_compiled is not None else local_stack
        comp = target_stack.enter_context(compiled_fleet(cx, pins, cwd=cwd, boxes=boxes))
        if keep_compiled is not None:
            keep_compiled.compiled = comp
            keep_compiled.pins = dict(pins)
            keep_compiled.boxes = {k: dict(v) for k, v in boxes.items()}
        blockers.extend(comp.errors)
        notes.extend(comp.notes)
        notes.extend(comp.uncommitted)
        if comp.result is None:
            return out
        out.unsupported = [str(u) for u in comp.result.unsupported]
        if out.unsupported and not opts.allow_unsupported:
            blockers.append(
                f"{len(out.unsupported)} bay.toml feature(s) cannot be deployed yet "
                "(see unsupported); remove them or pass --allow-unsupported"
            )
        out.wanted_data = comp.result.data()
        out.services_sha256 = compiler.body_digest(comp.result.body())
        diff_of = partial(
            diff_steps,
            project=project,
            mine=mine,
            resources=resources,
            running=_running_names(running),
            owners=comp.owners,
            running_scope=names,
        )
        out.steps = diff_of(current, out.wanted_data)
        # A changed build repo keeps its "changed: build" step and gets a note:
        # the box follows the new repo from the next push (rebuild.sh).
        notes.extend(repo_change_notes(current, out.wanted_data, out.steps))
        # Tailnet routes (spec M117/07): steps, and a blocker off the ingress env.
        from bay_cli import routes

        route_steps, route_blockers = routes.plan_routes(
            current, out.wanted_data, fleet_doc, box_env
        )
        out.steps.extend(route_steps)
        blockers.extend(route_blockers)
        if scope_of is not None:
            out.scope = scope_of(out.wanted_data, out.steps)
        if box_env is not None:
            fleet_boxes: Mapping[str, Any] = fleet_doc.get("boxes") or {}
            deployed = set(scopemod.env_boxes(fleet_boxes, box_env))
            if out.scope is not None:
                deployed &= set(out.scope.scope["boxes"])

            def host_map() -> Mapping[str, list[str]] | None:
                read = out.scope.maps.get(box_env) if out.scope is not None else None
                return read if read is not None else scopemod.host_map(cx, box_env)[0]

            out.steps.extend(
                catch_up_steps(
                    cx,
                    fleet_boxes,
                    box_env,
                    deployed,
                    receipt_entries,
                    current,
                    out.wanted_data,
                    out.steps,
                    diff_of,
                    host_map,
                )
            )
            # The vault of the box env holds the secrets of every deploy env on its
            # boxes, so one read checks them all.
            checked = names | _stepped_names(out.steps, out.wanted_data, fleet_boxes, deployed)
            out.missing, problem = _missing_secrets(
                cx, box_env, out.wanted_data, checked, secrets_check
            )
            if problem:
                blockers.append(problem)
            for m in out.missing:
                blockers.append(
                    f"secret {m['name']} is missing in the fleet for "
                    f"{box_env} (used by {', '.join(m['used_by'])})"
                )
            pitr_off = pitr_backup_disabled(cx, box_env, out.wanted_data, names)
            if pitr_off is not None:
                blockers.append(pitr_off)
        if opts.box_check and box_env is not None and not blockers:
            services_file = comp.services_file()
            assert services_file is not None
            checker = check_box or partial(default_box_check, config_files_root=comp.files_root)
            limit = scopemod.limit_for(out.scope.scope if out.scope else None, box_env)
            try:
                entries = (
                    checker(cx, box_env, services_file, hosts=limit)
                    if limit
                    else checker(cx, box_env, services_file)
                )
                out.box_checked = True
            except (BayError, OSError, SystemExit) as exc:
                blockers.append(f"the check on the box failed: {exc}")
            else:
                out.prediction = box_prediction(entries)
                blockers.extend(
                    f"the check on the box gave no prediction: {e}"
                    for e in out.prediction["errors"]
                )
                if not out.prediction["containers"] and not out.prediction["errors"]:
                    blockers.append("the check on the box gave no prediction")
                explained = {str(s["container"]) for s in out.steps if s["container"]}
                out.steps.extend(
                    box_steps(
                        out.prediction, explained, project=project, mine=mine, owners=comp.owners
                    )
                )
    return out


def _finish(
    cx: Context,
    plan: dict[str, Any],
    state: _FleetState,
    fleet_doc: Mapping[str, Any],
    box_checked: bool,
    box_env: str | None,
) -> dict[str, Any]:
    """The tail both plan kinds share: step ids, notes, dirty gate, id, verdict."""
    steps, blockers, notes = plan["steps"], plan["blockers"], plan["notes"]
    for i, step in enumerate(steps, start=1):
        step["id"] = f"s{i}"
    if not box_checked:
        notes.append(
            "the steps come from the compiled files alone; pass --remote to check them on the box"
        )
    scoped = scopemod.scope_note(plan.get("scope") or {}, str(plan.get("env")))
    if scoped is not None:
        notes.append(scoped)
    elif box_env is not None:
        notes.append(UNPLANNED_NOTE.format(box_env=box_env))
    backup_note = backup_disabled_note(cx, box_env, steps)
    if backup_note is not None:
        notes.append(backup_note)
    if box_env is not None:
        reached = [box_env, *(m.get("from_box_env") for m in plan.get("moves") or [])]
        others = scopemod.other_envs(fleet_doc, reached)
        # Not for a box that only catches up: the other boxes can have the list already.
        changes = any(s["kind"] == "tailnet" and BEHIND_WORDS not in s["reason"] for s in steps)
        if others and changes:
            notes.append(
                "the tailnet allowlist is for every box of the fleet, and this run deploys "
                f"{box_env} only; {', '.join(others)} takes it with its next deploy: run "
                + " and ".join(f"`bay deploy {e}`" for e in others)
            )
        lost = scopemod.lost_ingress_note(fleet_doc, steps, reached)
        if lost is not None:
            notes.append(lost)
    if state.dirty and any(s["risk"] == "destructive" for s in steps):
        blockers.append(
            "the fleet repo has uncommitted changes and a step is destructive; "
            "commit or drop the changes first"
        )
    # Unhashed: set by the caller that fast-forwarded the fleet first.
    plan.setdefault("fleet_sync", None)
    plan["reason"] = state.reason
    sha = body_sha256(plan)
    plan["plan_sha256"] = sha
    plan["plan_id"] = sha[:12]
    plan["approval"] = find_approval(cx, plan)
    # Every box env the run deploys: the plan's, and the old one of each move.
    add_run_blockers(
        cx,
        plan,
        state,
        [plan.get("box_env"), *(m.get("from_box_env") for m in plan.get("moves") or [])],
    )
    decide(plan)
    return plan


def add_run_blockers(
    cx: Context,
    plan: dict[str, Any],
    state: _FleetState,
    box_envs: Sequence[str | None],
    *,
    now: datetime | None = None,
) -> None:
    """The blockers that ``bay up --allow-older-bay``, ``--allow-dirty`` and ``--take-over`` skip.

    * ``bay_older``: the fleet's ``bay.compat.json`` names a newer Bay than this
      machine runs (:mod:`bay_cli.compat`). A file Bay cannot read
      (``compat_invalid``) or a ``compat_version`` it does not know
      (``compat_newer``) blocks too, and no flag skips those. ``bay_compat``
      holds the check (:meth:`bay_cli.compat.Check.to_dict`).
    * ``dirty``: the fleet has uncommitted paths (:func:`bay_cli.fleetsync.dirty_paths`:
      ``plans/`` and the first-deploy marker left out). Ansible reads the work tree,
      so they would deploy, and no other machine can see them.
    * ``env_busy``: another run deploys the box env now. A lock env record of any
      project on one of ``box_envs`` is ``pending`` with a ``claimed_at`` younger than
      :data:`bay_cli.fleetsync.CLAIM_FRESH_SECONDS`. A record of this very plan
      from this machine (the same run, started again) does not count. ``holder``
      names the claim. An older pending record does not block: it is HALF.

    Each goes into ``blockers`` (as text) and ``run_blockers`` (as a dict). Neither
    is hashed (:func:`body_sha256`), so the plan id stays the same. Call it after
    the plan id is set.
    """
    from bay_cli import compat, fleetsync

    gates: list[dict[str, Any]] = []
    floor = compat.for_cx(cx)
    plan["bay_compat"] = floor.to_dict()
    if floor.state == compat.OLDER:
        gates.append(
            {
                "reason": fleetsync.REASON_BAY_OLDER,
                "message": str(floor.message),
                "deployed_with": floor.deployed_with,
                "installed": floor.installed,
            }
        )
    elif floor.blocks:
        # Never skipped: Bay cannot tell which Bay may deploy this fleet.
        plan["blockers"].append(str(floor.message))
        plan["reason"] = plan.get("reason") or floor.reason
    elif floor.state == compat.UNKNOWN:
        plan.setdefault("notes", []).append(str(floor.message))
    owned = [p for p in state.dirty_paths if fleetsync.hand_edited(cx.fleet_root, p)]
    if owned:
        # Never skipped: the undo of a run puts these files back, so a hand edit
        # in them would be lost. Only Bay writes them. A services.yml whose hash
        # header matches (bay compile --working-tree) is an ordinary dirty file.
        message = fleetsync.owned_dirty_message(owned)
        plan["blockers"].append(message)
        plan["dirty_owned"] = {"paths": owned, "message": message}
        plan["reason"] = plan.get("reason") or fleetsync.REASON_DIRTY
    others = [p for p in state.dirty_paths if p not in owned]
    if others:
        refusal = fleetsync.dirty_refusal(others)
        gates.append(
            {
                "reason": fleetsync.REASON_DIRTY,
                "message": str(refusal),
                "paths": others,
            }
        )
    dead: list[dict[str, Any]] = []
    plan_scope = plan.get("scope")
    target_boxes: set[str] | None = (
        set(plan_scope["boxes"])
        if scopemod.is_limited(plan_scope) and plan_scope.get("boxes")
        else None
    )
    holder = foreign_claim(
        cx,
        {b for b in box_envs if b},
        str(plan["plan_id"]),
        now=now,
        dead=dead,
        scoped_boxes=target_boxes,
    )
    for d in dead:
        plan.setdefault("notes", []).append(
            f"{d['project']} {d['env']}: the pending claim of this machine's run (pid "
            f"{d['run'].split(':')[2]}, {d['claimed_at']}) has no process any more; "
            + REPAIR_NOTE
        )
    if holder is not None:
        gates.append(
            {
                "reason": fleetsync.REASON_ENV_BUSY,
                "message": env_busy_message(holder),
                "holder": holder,
            }
        )
    plan["run_blockers"] = gates
    plan["holder"] = holder
    plan["blockers"].extend(g["message"] for g in gates)
    if gates and plan.get("reason") is None:
        plan["reason"] = gates[0]["reason"]


def foreign_claim(
    cx: Context,
    box_envs: set[str],
    plan_id: str,
    *,
    now: datetime | None = None,
    dead: list[dict[str, Any]] | None = None,
    scoped_boxes: set[str] | None = None,
) -> dict[str, Any] | None:
    """The newest fresh claim of another run on ``box_envs``, or None.

    ``{"project", "env", "box_env", "claimed_by", "claimed_at", "plan_id", "expires_at"}``,
    plus ``clock_ahead_seconds`` when its ``claimed_at`` is more than two minutes
    ahead of this clock.

    A record whose ``claimed_run`` is this process's is its own (not counted). One
    that this machine can prove is gone (:func:`bay_cli.fleetsync.claim_state`:
    same machine, same pid namespace, the pid gone or reused) is not counted
    and is appended to ``dead``. A record blocks each box env that holds one of its
    ``claimed_boxes`` (every box its run deploys, the old box of a move
    included); a record with no such list blocks the env of its ``box``. When
    ``scoped_boxes`` is given, a pending claim whose ``claimed_boxes`` and
    ``half_boxes`` cover only disjoint boxes does not block (a claim with
    neither list covers every box of the env and blocks). Every other fresh
    pending record counts.
    ``claimed_by`` is never compared.
    """
    from datetime import timedelta

    from bay_cli import fleetsync

    if not box_envs:
        return None
    try:
        boxes = (load_fleet_doc(cx).get("boxes") or {})
    except (BayError, OSError, ValueError):
        boxes = {}
    found: list[dict[str, Any]] = []
    for stem, path in lock_files(cx.fleet_root):
        try:
            raw = lockfile.read(path)
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict):
            continue
        for env, record in sorted((raw.get("envs") or {}).items()):
            if not fleetsync.fresh_claim(record, now):
                continue
            listed = record.get("claimed_boxes")
            claimed = {str(b) for b in listed} if isinstance(listed, list) else set()
            own = {record["box"]} if isinstance(record.get("box"), str) else set()
            own_env = {(boxes.get(b) or {}).get("env") for b in own}
            hit = {(boxes.get(b) or {}).get("env") for b in claimed or own} & box_envs
            if not hit:
                continue
            # The project's own box env when it is hit, else the old one of its move.
            box_env = min(str(e) for e in hit & own_env or hit)
            if scoped_boxes is not None:
                # With claimed_boxes, an old half list still counts, a missing one does not.
                half = (
                    set(record.get("half_boxes") or [])
                    if claimed
                    else set(lockfile.half_boxes(record, scopemod.env_boxes(boxes, box_env)))
                )
                touched = claimed | half
                if touched and not (touched & scoped_boxes):
                    continue
            state = fleetsync.claim_state(record)
            if state == fleetsync.CLAIM_OWN:
                continue
            if state == fleetsync.CLAIM_DEAD:
                if dead is not None:
                    dead.append(
                        {"project": str(raw.get("name") or stem), "env": str(env),
                         "run": str(record.get("claimed_run")),
                         "claimed_at": str(record.get("claimed_at"))}
                    )
                continue
            when = fleetsync.claim_time(record)
            assert when is not None
            expires = when + timedelta(seconds=fleetsync.CLAIM_FRESH_SECONDS)
            holder: dict[str, Any] = {
                "project": str(raw.get("name") or stem),
                "env": str(env),
                "box_env": str(box_env),
                "claimed_by": str(record.get("claimed_by") or "another machine"),
                "claimed_at": str(record.get("claimed_at")),
                "plan_id": record.get("plan_id"),
                "expires_at": expires.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            ahead = fleetsync.clock_ahead(record, now)
            if ahead is not None:
                holder["clock_ahead_seconds"] = ahead
            found.append(holder)
    if not found:
        return None
    return max(found, key=lambda h: (h["claimed_at"], h["project"]))


#: The end of the plan note for a dead claim of this machine (:func:`repair_notes`).
REPAIR_NOTE = "this run repairs this host's own stopped run"


def repair_notes(plan: Mapping[str, Any]) -> list[str]:
    """The plan notes that say this run repairs a stopped run of this machine."""
    return [str(n) for n in plan.get("notes") or [] if str(n).endswith(REPAIR_NOTE)]


def env_busy_message(holder: Mapping[str, Any]) -> str:
    from bay_cli import fleetsync

    def hhmm(stamp: str) -> str:
        try:
            when = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        except ValueError:
            return stamp
        return fleetsync.local_hhmm(when)

    plan_id = holder.get("plan_id")
    text = (
        f"{holder['claimed_by']} is deploying {holder['box_env']} since "
        f"{hhmm(str(holder['claimed_at']))}{f' (plan {plan_id})' if plan_id else ''}. "
        "Wait for it. "
        f"If that run is dead, the claim expires at {hhmm(str(holder['expires_at']))}, "
        "or pass --take-over."
    )
    ahead = holder.get("clock_ahead_seconds")
    if ahead:
        text += (
            f" Note: that claim is {int(ahead) // 60} min {int(ahead) % 60} s ahead of this "
            f"machine's clock; the clocks of this machine and {holder['claimed_by']} differ."
        )
    return text


def _apply_moves(
    plan_moves: list[dict[str, Any]],
    steps: list[dict[str, Any]],
    blockers: list[str],
    notes: list[str],
    cx: Context,
) -> list[dict[str, Any]]:
    """Put each move's steps first; a destructive move without ``--data keep`` blocks."""
    lead: list[dict[str, Any]] = []
    for move in plan_moves:
        lead.extend(move_steps(move))
        blocker = move_blocker(move)
        if blocker:
            blockers.append(blocker)
        notes.extend(move_notes(move, stack_name(cx, move.get("from_box_env"))))
    return lead + steps


def make_plan(
    proj: ProjectRef,
    opts: PlanOptions,
    *,
    read_receipts: ReceiptReader | None = None,
    check_box: BoxCheck | None = None,
    keep_compiled: CompiledCache | None = None,
) -> dict[str, Any]:
    """Build the plan body, then its id, approval and verdict. Does not save it."""
    check_data_mode(opts.data)
    cx = proj.cx
    env = opts.env or proj.primary_env
    state = _fleet_state(cx)
    blockers: list[str] = list(state.blockers)
    notes: list[str] = list(proj.notes)

    # WANTED
    stale_cache = stale_cache_blocker(proj, opts.at)
    if stale_cache is not None:
        blockers.append(stale_cache)
    wanted = read_wanted(proj, opts.at, env)
    blockers.extend(wanted.problems)
    if wanted.commit and not wanted.problems and commit_on_remote(proj, wanted.commit) is not True:
        notes.append(
            _unpushed_note(proj, wanted.commit, adopt_pending(proj, env, wanted.commit))
        )
    if wanted.dirty:
        notes.append(
            f"the project has uncommitted changes; the plan uses commit "
            f"{(wanted.commit or '')[:12]} and ignores them"
        )
    if (
        not proj.in_fleet
        and opts.cwd_repo is not None
        and opts.cwd_repo.resolve() != proj.checkout.resolve()
    ):
        where = "its repo cache" if proj.source == "cache" else str(proj.checkout)
        notes.append(
            f"this command ran in {opts.cwd_repo}, but the fleet reads the project from {where}"
        )
    _check_wanted_doc(proj, wanted, env, blockers, proj.fleet)
    place = _placement(proj, env, wanted.doc, blockers)

    # PINNED
    lock_sha = lockfile.sha256_of(proj.lock_file)
    pinned_commit = lockfile.env_pin(proj.lock, env)
    pinned_doc = doc_at(proj, proj.lock.get("commit"))
    current, services_state = current_services(cx)
    _services_blockers(services_state, blockers)

    names_by_env = _env_names(proj, [pinned_doc, wanted.doc])
    mine = {n for names in names_by_env.values() for n in names.values()}
    env_names = set(names_by_env.get(env, {}).values())

    # RUNNING
    running, receipt_entries = _read_running(
        cx, opts, place.box_env, env_names, notes, read_receipts
    )

    # The scope (spec 2026-11-06): the boxes this run needs, from the compile.
    old_moves = [(place.move[0], box_and_env(proj.fleet, place.move[0])[1])] if place.move else []

    def scope_of(data: Mapping[str, Any] | None, found: list[dict[str, Any]]) -> scopemod.Result:
        return scopemod.compute(
            cx,
            proj.fleet,
            project=proj.name,
            box=place.box,
            box_env=place.box_env,
            moves=old_moves,
            steps=found,
            current=current,
            wanted=data,
            all_boxes=opts.all_boxes,
            group_var=lambda e, k: _group_var(cx, e, k),
        )

    # Compile WANTED and diff
    diff = _Diff()
    if wanted.doc is not None and not wanted.problems:
        diff = _compile_and_diff(
            cx,
            opts,
            pins={proj.name: wanted.commit} if wanted.commit else {},
            boxes={proj.name: {env: place.move[1]}} if place.move else {},
            cwd=proj.cwd,
            current=current,
            project=proj.name,
            mine=mine,
            names=env_names,
            resources=set((proj.fleet.get("resources") or {}).keys()),
            box_env=place.box_env,
            running=running,
            blockers=blockers,
            notes=notes,
            check_box=check_box,
            fleet_doc=proj.fleet,
            receipt_entries=receipt_entries,
            scope_of=scope_of,
            keep_compiled=keep_compiled,
        )
    scoped = diff.scope or scope_of(None, diff.steps)
    if keep_compiled is not None and scoped.maps:
        keep_compiled.host_maps.update(scoped.maps)
    notes.extend(scoped.notes)
    half_note = half_plan_note(proj, env, place.box, place.box_env, scoped.scope)
    if half_note is not None:
        notes.append(half_note)
    if place.box_env is not None:
        notes.extend(
            scopemod.drift_notes(
                cx.fleet_root,
                scoped.scope,
                scoped.maps,
                receipt_entries,
                place.box_env,
                env,
                cx.framework_root,
            )
        )
    order_steps, order_notes = project_order(proj, wanted, env, opts)
    diff.steps.extend(order_steps)
    notes.extend(order_notes)
    keep: list[str] = []
    code = project_code(proj, wanted, env, env_names, diff, receipt_entries, opts)
    if code is not None:
        notes.extend(code.info)
        blockers.extend(code.blockers)
        keep = code.keep
    # The first image (2.27.0): bay up builds it before the container pass.
    diff.steps.extend(
        first_image_steps(
            cx, proj, wanted, env, place.box_env, env_names, diff, receipt_entries
        )
    )
    moves: list[dict[str, Any]] = []
    if place.move:
        move = move_record(
            proj.fleet,
            proj.name,
            env,
            place.move[0],
            place.move[1],
            env_names,
            current,
            diff.wanted_data,
            data=opts.data,
        )
        if move is not None:
            moves.append(move)
    steps = _apply_moves(moves, diff.steps, blockers, notes, cx)
    if not steps and not blockers:
        from bay_cli import samesettings

        same_note = samesettings.no_change_note(proj, wanted.commit, pinned_commit)
        if same_note:
            notes.append(same_note)

    plan: dict[str, Any] = {
        "plan_version": PLAN_VERSION,
        "plan_id": "",
        "plan_sha256": "",
        "created_at": _now(),
        "project": proj.name,
        "env": env,
        "box": place.box,
        "box_env": place.box_env,
        "fleet": {
            "name": proj.fleet.get("name"),
            "commit": state.head,
            "dirty": state.dirty,
            "behind": state.behind,
        },
        "wanted": {
            "commit": wanted.commit,
            "toml_sha256": wanted.toml_sha256,
            "dirty": wanted.dirty,
            # Hashed: a fleet-level step does not hold every new value in its text,
            # so an approval binds to the content bay up writes.
            "services_sha256": diff.services_sha256,
        },
        "pinned": {"commit": pinned_commit, "lock_sha256": lock_sha},
        "running": running,
        "box_checked": diff.box_checked,
        "box_prediction": diff.prediction,
        "steps": steps,
        "unsupported": diff.unsupported,
        "missing_secrets": diff.missing,
        "blockers": blockers,
        "notes": notes,
        "verdict": "",
        "exit_code": 0,
        "approval": None,
        "stale": [],
        # Hashed: the boxes bay up deploys (spec 2026-11-06, 2.13.0).
        "scope": scoped.scope,
    }
    # Only a plan with a box move carries ``moves``: an older plan without the
    # key keeps its id.
    if moves:
        plan["moves"] = moves
    if keep:
        # Hashed: it changes what bay up does with the code.
        plan["code"] = {"keep": keep}
    return _finish(cx, plan, state, proj.fleet, diff.box_checked, place.box_env)


def project_order(
    proj: ProjectRef, wanted: Wanted, env: str, opts: PlanOptions
) -> tuple[list[dict[str, Any]], list[str]]:
    """:func:`pin_order` for one project of a plan; nothing for a ``bay rollback``
    (``code_order`` is off) and for the adopt commit, which moves no code."""
    if (
        not opts.code_order
        or wanted.doc is None
        or wanted.problems
        or adopt_pending(proj, env, wanted.commit)
    ):
        return [], []
    return pin_order(proj, env, lockfile.env_pin(proj.lock, env), wanted.commit)


def project_code(
    proj: ProjectRef,
    wanted: Wanted,
    env: str,
    env_names: set[str],
    diff: _Diff,
    receipt_entries: list[dict[str, Any]],
    opts: PlanOptions,
) -> CodeStatus | None:
    """:func:`code_status` for one project of a plan; its code steps go into ``diff.steps``.

    The one-project plan and the whole-environment plan both call this, so a
    ``bay up <env>`` moves code only forward exactly as ``bay up`` of one
    project does. None when there is no WANTED document or no receipt.
    """
    if wanted.doc is None or not receipt_entries:
        return None
    from bay_cli import bay_toml

    built = {
        n
        for n in env_names
        if "build" in ((diff.wanted_data.get("services") or {}).get(n) or {})
        or "build" in ((diff.wanted_data.get("accessories") or {}).get(n) or {})
    }
    # Only build containers carry this project's code; a pulled image's
    # revision label names someone else's repo.
    # The pin counts as the running code when it is among the image's own
    # commit tags (a config-only push added a second one). Not for an
    # in-fleet project: its pin is a fleet commit, never a code commit.
    pinned = lockfile.env_pin(proj.lock, env)
    code_pin = None if proj.in_fleet else pinned
    commits = {
        name: c
        for name, c in running_commits(receipt_entries, env_names, pin=code_pin).items()
        if name in built
    }
    track = bay_toml.track(wanted.doc, env)
    unchanged = (
        no_input_change_containers(proj, diff.wanted_data, wanted.doc, wanted.commit, commits)
        if track == "branch" and opts.code_order and not adopt_pending(proj, env, wanted.commit)
        else set()
    )
    code = code_status(
        commits,
        project=proj.name,
        track=track,
        in_fleet=proj.in_fleet,
        pinned_commit=pinned,
        wanted_commit=wanted.commit,
        frozen=(proj.lock.get("envs") or {}).get(env),
        # The adopt commit moves no code (bay up passes no code target).
        order=_code_orderer(proj)
        if opts.code_order and not adopt_pending(proj, env, wanted.commit)
        else None,
        force_code=opts.force_code,
        no_input_change=unchanged,
        forward=partial(descends, proj)
        if opts.code_order and not adopt_pending(proj, env, wanted.commit)
        else None,
    )
    explained = {str(s["container"]) for s in diff.steps if s["container"]}
    diff.steps.extend(
        s for s in code.steps if s["risk"] == "destructive" or s["container"] not in explained
    )
    if opts.rollback_code:
        pushed = rollback_pushed_steps(
            project=proj.name,
            env=env,
            in_fleet=proj.in_fleet,
            pinned_commit=pinned,
            targets={n: c for n, c in opts.rollback_code.items() if n in built},
            running=running_rows(receipt_entries, built, pin=code_pin),
        )
        diff.steps.extend(pushed)
        if pushed:
            code.info.append(
                "this is a bay rollback: after bay approve, run the same bay rollback "
                "again (not bay up)"
            )
    # A build container the box runs with no known commit: no step (there is
    # nothing to compare), but the plan names it. bay up sends a code target
    # for it exactly when it sends one for any build container of the project
    # (apply._code_targets): an app-repo project, not the adopt commit. In
    # track pin that target is strict, and the note says up may stop.
    sends = not proj.in_fleet and not adopt_pending(proj, env, wanted.commit)
    code.info.extend(
        unknown_code_note(
            name, box, wanted.commit if sends else None, strict=sends and track == "pin"
        )
        for name, box in unknown_code(receipt_entries, built, pin=code_pin)
    )
    return code


# ── The first image (2.27.0) ────────────────────────────────────────────────

#: Build strategies ``bay up`` builds a first image for. ``push`` is the old
#: name of ``remote`` (roles/git_deploy/tasks/resolve_strategy.yml).
FIRST_IMAGE_STRATEGIES = ("local", "remote", "push")


def build_strategy(entry: Mapping[str, Any], default: Any) -> str | None:
    """The build strategy of a compiled entry, as ``resolve_strategy.yml`` resolves it.

    ``default`` is ``git_deploy_build_strategy`` from plain group_vars (None:
    unset, so the role default ``local``). ``push`` reads as ``remote``. None
    when the value is a Jinja expression: only Ansible can resolve it.
    """
    build = entry.get("build")
    strategy = build.get("strategy") if isinstance(build, Mapping) else None
    value = strategy if strategy is not None else default
    if value is None:
        return "local"
    text = str(value)
    if "{{" in text:
        return None
    return "remote" if text == "push" else text


def not_running(
    entries: list[dict[str, Any]], names: set[str], pin: str | None = None
) -> set[str] | None:
    """The ``names`` that no receipt lists as running. None when Bay cannot tell.

    A container runs when a receipt lists it, unless the row is marked
    ``failed`` and names no commit (a create that failed: the first ``bay up``
    of a build app before 2.27.0, or a build that made no image). None when no
    receipt was read, a box could not be read, or a receipt has no container
    list (a box with no receipt file yet has none, and runs nothing).
    """
    if not entries:
        return None
    running: set[str] = set()
    for entry in entries:
        if entry.get("error"):
            return None
        receipt = entry.get("receipt")
        if receipt is None:
            continue
        if not isinstance(receipt, Mapping) or not isinstance(receipt.get("containers"), list):
            return None
        for c in receipt["containers"]:
            if not isinstance(c, Mapping) or c.get("name") not in names:
                continue
            if c.get("failed") is True and receipt_row_code(c, pin)[0] is None:
                continue
            running.add(str(c["name"]))
    return set(names) - running


def first_image_steps(
    cx: Context,
    proj: ProjectRef,
    wanted: Wanted,
    env: str,
    box_env: str | None,
    env_names: set[str],
    diff: _Diff,
    receipt_entries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """One step ``image``/``create`` per build container of ``proj`` with no image yet.

    A build container is a compiled service with ``build``, strategy ``local``
    or ``remote``, that does not share the build of another container
    (``build.shared_from``). It has no image yet when the plan creates it (a
    ``container``/``create`` step), or when the receipts list no running
    container of that name (:func:`not_running`): the retry after a failed
    first ``bay up``, whose compile already holds the container. With no
    receipt, only the first rule holds.

    ``bay up`` turns these steps into the ``first_image`` tag and the
    ``bay_first_image`` extra var: the ``git_deploy`` role builds the image
    before the container pass (roles/git_deploy/tasks/first_image.yml).
    """
    if wanted.doc is None or box_env is None:
        return []
    services = diff.wanted_data.get("services") or {}
    default = _group_var(cx, box_env, "git_deploy_build_strategy")
    built: dict[str, str | None] = {}
    for name in sorted(env_names):
        entry = services.get(name)
        if not isinstance(entry, Mapping) or not isinstance(entry.get("build"), Mapping):
            continue
        if entry["build"].get("shared_from"):
            continue  # it re-tags or pulls the image of its main container
        strategy = build_strategy(entry, default)
        if strategy is not None and strategy not in FIRST_IMAGE_STRATEGIES:
            continue  # registry: Bay does not build it
        built[name] = strategy
    if not built:
        return []
    created = {
        str(s["container"])
        for s in diff.steps
        if s.get("kind") == "container" and s.get("action") == "create"
    }
    code_pin = None if proj.in_fleet else lockfile.env_pin(proj.lock, env)
    absent = not_running(receipt_entries, set(built), pin=code_pin) or set()
    branch_head = proj.in_fleet or adopt_pending(proj, env, wanted.commit) or not wanted.commit
    steps: list[dict[str, Any]] = []
    for name, strategy in built.items():
        if name not in created and name not in absent:
            continue
        build = services[name]["build"]
        what = (
            f"the head of branch {build.get('branch') or 'main'}"
            if branch_head
            else str(wanted.commit)[:12]
        )
        where = {
            "remote": "on the build server",
            "local": "on the box",
        }.get(str(strategy), "on the build server or on the box")
        steps.append(
            _step(
                "image",
                "create",
                "safe",
                f"first image of {name}: bay up builds {what} {where} before it creates "
                "the container; this takes as long as a build",
                container=name,
                project=proj.name,
                source="compile" if name in created else "box",
            )
        )
    return steps


def _services_blockers(state: str, blockers: list[str]) -> None:
    if state == "foreign":
        blockers.append("the fleet's services file was not written by bay; run `bay import` first")
    elif state == "edited":
        blockers.append(
            "the fleet's services file was edited by hand since the last compile; "
            "move the change into bay.toml or bay.fleet.toml"
        )


def _read_running(
    cx: Context,
    opts: PlanOptions,
    box_env: str | None,
    names: set[str],
    notes: list[str],
    read_receipts: ReceiptReader | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """``(running slice, raw receipt entries)``; the entries feed :func:`code_status`."""
    running: dict[str, Any] = {"checked": False, "receipt_sha256": None, "boxes": []}
    entries: list[dict[str, Any]] = []
    if opts.read_running and box_env is not None:
        reader = read_receipts or default_receipt_reader
        entries = reader(cx, box_env)
        running = running_slice(entries, names)
        for b in running["boxes"]:
            if b.get("error"):
                notes.append(f"box {b.get('box') or box_env}: {b['error']}")
    elif not opts.read_running:
        notes.append("the box receipt was not read (--no-remote)")
    return running, entries


# ── The whole environment ───────────────────────────────────────────────────


def fleet_projects(cx: Context) -> list[str]:
    """Every project of the fleet: a lock (either form) or ``projects/<name>/bay.toml``."""
    root = cx.fleet_root / PROJECTS_DIR
    if not root.is_dir():
        return []
    names = {stem for stem, _ in lock_files(cx.fleet_root)}
    names |= {p.name for p in root.iterdir() if p.is_dir() and (p / "bay.toml").is_file()}
    return sorted(names)


def make_env_plan(
    cx: Context,
    opts: PlanOptions,
    *,
    ats: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    read_receipts: ReceiptReader | None = None,
    check_box: BoxCheck | None = None,
    keep_compiled: CompiledCache | None = None,
) -> dict[str, Any]:
    """One plan for every project that has ``[deploy.<env>]``: ``bay plan <env>`` in a fleet.

    Each project is read at its WANTED commit (``ats`` overrides some, for a
    recheck), the fleet is compiled once, and every step carries the project
    it belongs to. The record has ``project: null`` and lists the projects in
    ``projects``. Verdict and exit code as for one project.

    Route-only: when no project has ``[deploy.<env>]`` and ``<env>`` is the
    box env of ``[tailnet] ingress_box``, the plan compiles the whole fleet at
    its pins (:func:`_route_only_diff`) with ``box_env`` set to ``<env>``.
    ``projects`` stays empty, and the steps are the route steps plus any other
    compile difference. Any other env with no project gets a note and no
    compile.
    """
    check_data_mode(opts.data)
    layout.note_pending(cx.fleet_root)
    fleet_doc = load_fleet_doc(cx)
    env = opts.env or str(fleet_doc.get("primary_env", "production"))
    state = _fleet_state(cx)
    blockers: list[str] = list(state.blockers)
    notes: list[str] = []

    members: list[tuple[ProjectRef, Wanted]] = []
    for name in fleet_projects(cx):
        try:
            proj = load_project(cx, name, cwd=cwd)
        except BayError as exc:
            blockers.append(f"{name}: {exc}")
            continue
        notes.extend(f"{name}: {n}" for n in proj.notes if not n.startswith("fleet layout"))
        at = (ats or {}).get(name)
        wanted = read_wanted(proj, at, env)
        if wanted.doc is None:
            blockers.extend(f"{name}: {p}" for p in wanted.problems)
            continue
        if env not in (wanted.doc.get("deploy") or {}):
            continue
        stale_cache = stale_cache_blocker(proj, at)
        if stale_cache is not None:
            blockers.append(f"{name}: {stale_cache}")
        blockers.extend(f"{name}: {p}" for p in wanted.problems)
        _check_wanted_doc(proj, wanted, env, blockers, fleet_doc)
        if wanted.commit and commit_on_remote(proj, wanted.commit) is not True:
            adopt_commit = adopt_pending(proj, env, wanted.commit)
            notes.append(f"{name}: {_unpushed_note(proj, wanted.commit, adopt_commit)}")
        if wanted.dirty:
            notes.append(
                f"{name} has uncommitted changes; the plan uses commit "
                f"{(wanted.commit or '')[:12]} and ignores them"
            )
        members.append((proj, wanted))

    current, services_state = current_services(cx)
    _services_blockers(services_state, blockers)

    projects: list[dict[str, Any]] = []
    placements: dict[str, _Placement] = {}
    env_names: dict[str, set[str]] = {}
    by_box_env: dict[str, list[str]] = {}
    for proj, wanted in members:
        place = _placement(proj, env, wanted.doc, blockers, label=f"{proj.name}: ")
        placements[proj.name] = place
        if place.box_env is not None:
            by_box_env.setdefault(place.box_env, []).append(proj.name)
        pinned_doc = doc_at(proj, proj.lock.get("commit"))
        env_names[proj.name] = set(
            _env_names(proj, [pinned_doc, wanted.doc]).get(env, {}).values()
        )
        projects.append(
            {
                "name": proj.name,
                "box": place.box,
                "box_env": place.box_env,
                "wanted": {
                    "commit": wanted.commit,
                    "toml_sha256": wanted.toml_sha256,
                    "dirty": wanted.dirty,
                },
                "pinned": {
                    "commit": lockfile.env_pin(proj.lock, env),
                    "lock_sha256": lockfile.sha256_of(proj.lock_file),
                },
            }
        )
    route_only = False
    if not members:
        from bay_cli import routes

        route_only = routes.ingress_env(fleet_doc) == env
        if route_only:
            notes.append(f"route-only plan for {env}")
        else:
            notes.append(f"no project of fleet {fleet_doc.get('name')} has [deploy.{env}]")
    if len(by_box_env) > 1:
        blockers.append(
            f"the projects of {env} sit on boxes of more than one box environment ("
            + "; ".join(f"{e}: {', '.join(n)}" for e, n in sorted(by_box_env.items()))
            + "); plan them one at a time with --project"
        )
    box_env = next(iter(by_box_env)) if len(by_box_env) == 1 else None
    boxes_used = {p["box"] for p in projects}
    box = next(iter(boxes_used)) if len(boxes_used) == 1 else None
    if route_only:
        # Route-only: the box env of the ingress box, where the routes deploy.
        box_env = env
        box = str((fleet_doc.get("tailnet") or {}).get("ingress_box"))
    all_names = set().union(*env_names.values()) if env_names else set()

    running, receipt_entries = _read_running(cx, opts, box_env, all_names, notes, read_receipts)

    diff = _Diff()
    if route_only:
        diff = _route_only_diff(
            cx,
            opts,
            env,
            cwd,
            current,
            running,
            blockers,
            notes,
            check_box,
            fleet_doc,
            receipt_entries=receipt_entries,
            keep_compiled=keep_compiled,
        )
    elif members and not any(w.problems for _, w in members):
        diff = _compile_and_diff(
            cx,
            opts,
            pins={p.name: w.commit for p, w in members if w.commit},
            boxes={n: {env: pl.move[1]} for n, pl in placements.items() if pl.move},
            cwd=cwd,
            current=current,
            project=None,
            mine=set(),
            names=all_names,
            resources=set((fleet_doc.get("resources") or {}).keys()),
            box_env=box_env,
            running=running,
            blockers=blockers,
            notes=notes,
            check_box=check_box,
            fleet_doc=fleet_doc,
            receipt_entries=receipt_entries,
            keep_compiled=keep_compiled,
        )
    # Code against config, per project, as the one-project plan does it.
    keep: list[str] = []
    for proj, wanted in members:
        order_steps, order_notes = project_order(proj, wanted, env, opts)
        diff.steps.extend(order_steps)
        notes.extend(f"{proj.name}: {line}" for line in order_notes)
        code = project_code(proj, wanted, env, env_names[proj.name], diff, receipt_entries, opts)
        if code is None:
            continue
        notes.extend(f"{proj.name}: {line}" for line in code.info)
        blockers.extend(f"{proj.name}: {line}" for line in code.blockers)
        keep.extend(code.keep)
    for proj, wanted in members:
        diff.steps.extend(
            first_image_steps(
                cx,
                proj,
                wanted,
                env,
                placements[proj.name].box_env,
                env_names[proj.name],
                diff,
                receipt_entries,
            )
        )
    moves: list[dict[str, Any]] = []
    for proj, _ in members:
        place = placements[proj.name]
        if not place.move:
            continue
        move = move_record(
            fleet_doc,
            proj.name,
            env,
            place.move[0],
            place.move[1],
            env_names[proj.name],
            current,
            diff.wanted_data,
            data=opts.data,
        )
        if move is not None:
            moves.append(move)
    steps = _apply_moves(moves, diff.steps, blockers, notes, cx)

    plan: dict[str, Any] = {
        "plan_version": PLAN_VERSION,
        "plan_id": "",
        "plan_sha256": "",
        "created_at": _now(),
        "project": None,
        "projects": projects,
        "env": env,
        "box": box,
        "box_env": box_env,
        "fleet": {
            "name": fleet_doc.get("name"),
            "commit": state.head,
            "dirty": state.dirty,
            "behind": state.behind,
        },
        "wanted": {
            "commit": None,
            "toml_sha256": None,
            "dirty": any(bool(w.dirty) for _, w in members),
            "services_sha256": diff.services_sha256,
        },
        "pinned": {"commit": None, "lock_sha256": None},
        "running": running,
        "box_checked": diff.box_checked,
        "box_prediction": diff.prediction,
        "steps": steps,
        "unsupported": diff.unsupported,
        "missing_secrets": diff.missing,
        "blockers": blockers,
        "notes": notes,
        "verdict": "",
        "exit_code": 0,
        "approval": None,
        "stale": [],
    }
    if moves:
        plan["moves"] = moves
    if keep:
        # Hashed: it changes what bay up does with the code.
        plan["code"] = {"keep": sorted(keep)}
    return _finish(cx, plan, state, fleet_doc, diff.box_checked, box_env)


def _route_only_diff(
    cx: Context,
    opts: PlanOptions,
    env: str,
    cwd: Path | None,
    current: Mapping[str, Any],
    running: Mapping[str, Any],
    blockers: list[str],
    notes: list[str],
    check_box: BoxCheck | None,
    fleet_doc: Mapping[str, Any],
    *,
    receipt_entries: Sequence[Mapping[str, Any]] = (),
    keep_compiled: CompiledCache | None = None,
) -> _Diff:
    """The diff of a route-only plan: the whole fleet at its pins against PINNED.

    The compile is the one ``bay compile`` makes (no pin moves), with the box
    env of the ingress box. A route-only ``bay up`` pins nothing, so a step
    of a project would land in the services file with no lock behind it:
    that blocks, and the project gets its own ``bay up``.
    """
    diff = _compile_and_diff(
        cx,
        opts,
        pins={},
        boxes={},
        cwd=cwd,
        current=current,
        project=None,
        mine=set(),
        names=set(),
        resources=set((fleet_doc.get("resources") or {}).keys()),
        box_env=env,
        running=running,
        blockers=blockers,
        notes=notes,
        check_box=check_box,
        fleet_doc=fleet_doc,
        receipt_entries=receipt_entries,
        keep_compiled=keep_compiled,
    )
    owned = sorted({str(s["project"]) for s in diff.steps if s.get("project")})
    if owned:
        blockers.append(
            f"route-only plan for {env}: the compile also changes project(s) "
            f"{', '.join(owned)}, and a route-only bay up pins nothing; "
            "run bay up for those projects first"
        )
    return diff


def _stepped_names(
    steps: Sequence[Mapping[str, Any]],
    wanted: Mapping[str, Any],
    boxes: Mapping[str, Any],
    deployed: Collection[str],
) -> set[str]:
    """The containers that a step of the plan touches and that run on a ``deployed`` box.

    Another deploy env of the project (or another project) on the same box: the
    run creates or changes its containers too, so their secrets must be there. A
    container with no step already runs, and it must not block this plan.
    """
    entries = _entries(wanted)
    regions = [scopemod.region_of(boxes, b) for b in deployed]
    out: set[str] = set()
    for step in steps:
        name = str(step.get("container") or step.get("resource"))
        if step.get("kind") in ("container", "resource", "secret", "database") and name in entries:
            if any(scopemod.active_on(entries[name], r) for r in regions):
                out.add(name)
    return out


def _missing_secrets(
    cx: Context,
    box_env: str,
    wanted_data: Mapping[str, Any],
    names: set[str],
    secrets_check: Any,
) -> tuple[list[dict[str, Any]], str | None]:
    services = {k: v for k, v in (wanted_data.get("services") or {}).items() if k in names}
    accessories = {k: v for k, v in (wanted_data.get("accessories") or {}).items() if k in names}
    required = secrets_check.required_secrets(services, accessories)
    if not required:
        return [], None
    try:
        held = secrets_check.vault_names(cx, box_env)
    except secrets_check.SecretsUncheckable as exc:
        return [], f"cannot check the secrets for {box_env}: {exc}"
    return [m.to_dict() for m in secrets_check.compare(required, held)], None


def decide(plan: dict[str, Any]) -> None:
    """Set ``verdict`` and ``exit_code``: blocked, then stale, then approve, else auto."""
    if plan["blockers"]:
        verdict = "blocked"
    elif plan.get("stale"):
        verdict = "stale"
    elif any(s["risk"] in ("destructive", "shared") for s in plan["steps"]) and not plan.get(
        "approval"
    ):
        verdict = "approve"
    else:
        verdict = "auto"
    plan["verdict"] = verdict
    plan["exit_code"] = VERDICT_EXIT[verdict]


# ── Saved plans and approvals ───────────────────────────────────────────────


def plans_dir(cx: Context) -> Path:
    return cx.fleet_root / PLANS_DIR


def plan_file(cx: Context, plan_id: str) -> Path:
    return plans_dir(cx) / f"{plan_id}.json"


def approval_file(cx: Context, plan_id: str) -> Path:
    return plans_dir(cx) / f"{plan_id}{APPROVED_SUFFIX}"


def save(cx: Context, plan: Mapping[str, Any]) -> Path:
    path = plan_file(cx, str(plan["plan_id"]))
    return atomic_write_text(path, json.dumps(plan, indent=2) + "\n")


def load_saved(cx: Context, plan_id: str) -> dict[str, Any]:
    if not plan_id or not all(c in "0123456789abcdef" for c in plan_id):
        raise BayError(f"not a plan id: {plan_id}")
    path = plan_file(cx, plan_id)
    if not path.is_file():
        raise BayError(
            f"no saved plan {plan_id} in {plans_dir(cx)}",
            code=ErrorCode.NOT_FOUND,
            hint="Run `bay plan` to make one.",
        )
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise BayError(f"{path} is not a plan")
    return data


def find_approval(cx: Context, plan: Mapping[str, Any]) -> dict[str, Any] | None:
    path = approval_file(cx, str(plan["plan_id"]))
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("plan_sha256") != plan["plan_sha256"]:
        return None
    return {"reason": data.get("reason"), "approved_at": data.get("approved_at")}


def _verdict_without_run_blockers(plan: Mapping[str, Any]) -> str | None:
    """The verdict of ``plan`` with its run blockers left out.

    A run blocker (:func:`add_run_blockers`: a dirty fleet, a claim of another
    machine, an older Bay) is not hashed and says nothing about what the plan
    does; ``bay up`` skips each one with its own flag. So it must not stop
    ``bay approve`` either: else a plan with a shared step on a dirty fleet
    could only run with ``--force``. Every other blocker still refuses.
    """
    gates = plan.get("run_blockers") or []
    if plan.get("verdict") != "blocked" or not gates:
        return plan.get("verdict")
    messages = {str(g.get("message")) for g in gates}
    trial = {**plan, "blockers": [b for b in plan.get("blockers") or [] if b not in messages]}
    decide(trial)
    return trial["verdict"]


def approve(cx: Context, plan_id: str, reason: str) -> Path:
    if not reason.strip():
        raise BayError("an approval needs a reason", hint='Pass --reason "<why>".')
    saved = load_saved(cx, plan_id)
    verdict = _verdict_without_run_blockers(saved)
    if verdict in ("blocked", "stale"):
        raise BayError(
            f"plan {plan_id} is {verdict}; an approval cannot fix that",
            hint="Fix the blockers and run `bay plan` again.",
        )
    if body_sha256(saved) != saved.get("plan_sha256"):
        raise BayError(f"plan {plan_id} was changed after it was saved")
    path = approval_file(cx, plan_id)
    return atomic_write_text(
        path,
        json.dumps(
            {
                "plan_id": plan_id,
                "plan_sha256": saved["plan_sha256"],
                "reason": reason.strip(),
                "approved_at": _now(),
            },
            indent=2,
        )
        + "\n",
    )


def _lock_shas(plan: Mapping[str, Any]) -> dict[str, Any]:
    """``{project: lock sha256}`` of every project a plan covers."""
    if plan.get("projects") is not None:
        return {p["name"]: p["pinned"]["lock_sha256"] for p in plan["projects"]}
    return {plan["project"]: plan["pinned"]["lock_sha256"]}


def stale_reasons(saved: Mapping[str, Any], fresh: Mapping[str, Any]) -> list[str]:
    """Why a saved plan no longer holds. Empty when it still does."""
    reasons: list[str] = []
    before, after = _lock_shas(saved), _lock_shas(fresh)
    for name in sorted(set(before) & set(after)):
        if before[name] != after[name]:
            reasons.append(
                f"the pin moved: {PROJECTS_DIR}/{name}/{LOCK_FILE} changed since the plan"
            )
    s_scope, f_scope = saved.get("scope"), fresh.get("scope")
    if s_scope != f_scope and (s_scope is not None or fresh.get("project") is not None):
        reasons.append(
            "the scope changed: the plan runs on "
            + _scope_words(s_scope)
            + ", a new plan runs on "
            + _scope_words(f_scope)
        )
    s_run, f_run = saved["running"], fresh["running"]
    if (
        s_run.get("checked")
        and f_run.get("checked")
        and (s_run.get("receipt_sha256") != f_run.get("receipt_sha256"))
    ):
        reasons.append("the box changed: its receipt for this project differs from the plan")
    if not reasons and saved["plan_id"] != fresh["plan_id"]:
        keys = sorted((set(saved) | set(fresh)) - set(_UNHASHED))
        changed = [k for k in keys if saved.get(k) != fresh.get(k)]
        if changed:
            reasons.append("the plan inputs changed since the plan: " + ", ".join(changed))
        else:
            reasons.append("plan id differs but no input changed")
    return reasons


def _scope_words(scope: Mapping[str, Any] | None) -> str:
    if not scope:
        return "every box (a plan made before 2.13)"
    if scope.get("all_boxes"):
        return "every box"
    return "box " + ", ".join(scope.get("boxes") or [])


def refuse_all_boxes(saved: Mapping[str, Any], all_boxes: bool) -> None:
    """``--all-boxes`` with a saved plan whose scope is not every box: refuse."""
    scope = saved.get("scope")
    if not all_boxes or not scopemod.is_limited(scope):
        return
    assert scope is not None
    env, project = saved.get("env"), saved.get("project")
    raise BayError(
        f"plan {saved.get('plan_id')} runs on box {', '.join(scope['boxes'])} only, "
        "and --all-boxes asks for every box",
        hint=f"Plan again with --all-boxes: bay plan {env} --project {project} --all-boxes",
    )


def saved_all_boxes(saved: Mapping[str, Any]) -> bool:
    """True when the saved plan was made with ``--all-boxes``."""
    return (saved.get("scope") or {}).get("why") == scopemod.WHY_FLAG


def saved_data_mode(saved: Mapping[str, Any]) -> str | None:
    """The ``--data`` a saved plan was made with (read from its moves)."""
    modes = {m.get("data") for m in saved.get("moves") or []}
    return DATA_KEEP if DATA_KEEP in modes else None


def _refuse_remove_plan(saved: Mapping[str, Any]) -> None:
    """A ``bay remove`` plan is checked again by :mod:`bay_cli.remove`, never here."""
    if saved.get("remove"):
        raise BayError(
            f"plan {saved.get('plan_id')} removes {saved.get('project')}; it is not a deploy plan",
            hint=f"Apply it with `bay up {saved.get('env')} --plan-id {saved.get('plan_id')}`.",
        )


MIGRATION_NOTE = "fleet commit moved by the layout migration only"


def _absorb_migration(cx: Context, saved: Mapping[str, Any], fresh: dict[str, Any]) -> None:
    """Keep a plan fresh when only the lock migration moved the fleet commit.

    ``bay up --plan-id`` moves the locks into project folders first, and that
    is a fleet commit. When the diff from the saved commit to HEAD is that move
    and nothing else (:func:`bay_cli.layout.is_migration_only_diff`), the plan
    inputs did not change: the fresh plan keeps the saved fleet commit, so its
    id, its approval and the receipt's plan id still match. Says so in a note.
    """
    from bay_cli import layout

    old = (saved.get("fleet") or {}).get("commit")
    new = fresh["fleet"]["commit"]
    if not old or not new or old == new:
        return
    if not layout.is_migration_only_diff(cx.fleet_root, old, new):
        return
    fresh["fleet"]["commit"] = old
    fresh["notes"] = [*fresh.get("notes", []), MIGRATION_NOTE]
    sha = body_sha256(fresh)
    fresh["plan_sha256"] = sha
    fresh["plan_id"] = sha[:12]
    fresh["approval"] = find_approval(cx, fresh)


def saved_force_code(saved: Mapping[str, Any]) -> bool:
    """True when the saved plan was made with ``--force-code`` (read from its steps).

    Only the step that the flag makes: another destructive ``image`` step (WANTED
    older than the pin, a rollback) needs an approval and says nothing of the flag.
    """
    return any(
        s.get("kind") == "image" and FORCE_CODE_WORDS in str(s.get("reason"))
        for s in saved.get("steps") or []
    )


def _refuse_other_env(saved: Mapping[str, Any], opts: PlanOptions) -> None:
    """The env a person types with ``--plan-id`` must be the env of the plan."""
    env = saved.get("env")
    if opts.env is not None and opts.env != env:
        raise BayError(
            f"plan {saved.get('plan_id')} deploys {env}, not {opts.env}",
            hint=f"Run it with {env} or with no environment, or make a plan for {opts.env}: "
            f"bay plan {opts.env}",
        )


def _refuse_other_commit(proj: ProjectRef, saved: Mapping[str, Any], at: str | None) -> None:
    """``--at`` with ``--plan-id`` must name the commit of the plan (a short one too)."""
    if at is None:
        return
    env, planned = str(saved["env"]), saved["wanted"]["commit"]
    asked = read_wanted(proj, at, env).commit
    if asked is None or asked != planned:
        found = f"is {asked[:12]}" if asked else f"names no commit of {proj.name}"
        raise BayError(
            f"plan {saved.get('plan_id')} deploys commit {str(planned)[:12]}, and --at {at} "
            f"{found}",
            hint="Leave --at out, or make a plan for that commit: "
            f"bay plan {env} --project {proj.name} --at {at}",
        )


def recheck(
    proj: ProjectRef,
    saved: Mapping[str, Any],
    opts: PlanOptions,
    *,
    read_receipts: ReceiptReader | None = None,
    check_box: BoxCheck | None = None,
    keep_compiled: CompiledCache | None = None,
) -> dict[str, Any]:
    """Plan again with the saved plan's env, commit and checks. Mark it stale when it moved.

    A plan made with a box check is checked again on the box, so the two bodies
    can match. Without that the ``box_checked`` and ``box_prediction`` fields
    would always differ and the plan would look stale. An env or an ``--at``
    that differs from the plan is refused.
    """
    _refuse_remove_plan(saved)
    if saved.get("project") != proj.name:
        raise BayError(
            f"plan {saved.get('plan_id')} is for project {saved.get('project')}, not {proj.name}"
        )
    _refuse_other_env(saved, opts)
    _refuse_other_commit(proj, saved, opts.at)
    refuse_all_boxes(saved, opts.all_boxes)
    again = PlanOptions(
        env=str(saved["env"]),
        at=saved["wanted"]["commit"],
        read_running=opts.read_running or bool(saved["running"].get("checked")),
        box_check=opts.box_check or bool(saved.get("box_checked")),
        allow_unsupported=opts.allow_unsupported,
        cwd_repo=opts.cwd_repo,
        data=opts.data or saved_data_mode(saved),
        # A plan made with --force-code carries its destructive image step;
        # re-plan with the flag so the two bodies match.
        force_code=opts.force_code or saved_force_code(saved),
        code_order=opts.code_order,
        # The saved plan's scope: a plan made with --all-boxes is checked with it.
        all_boxes=opts.all_boxes or saved_all_boxes(saved),
    )
    fresh = make_plan(
        proj,
        again,
        read_receipts=read_receipts,
        check_box=check_box,
        keep_compiled=keep_compiled,
    )
    _absorb_migration(proj.cx, saved, fresh)
    fresh["stale"] = stale_reasons(saved, fresh)
    decide(fresh)
    return fresh


def recheck_env(
    cx: Context,
    saved: Mapping[str, Any],
    opts: PlanOptions,
    *,
    cwd: Path | None = None,
    read_receipts: ReceiptReader | None = None,
    check_box: BoxCheck | None = None,
    keep_compiled: CompiledCache | None = None,
) -> dict[str, Any]:
    """:func:`recheck` for a whole-environment plan: each project at its saved commit."""
    _refuse_remove_plan(saved)
    if saved.get("project") is not None or saved.get("projects") is None:
        raise BayError(
            f"plan {saved.get('plan_id')} is for project {saved.get('project')}, "
            "not for a whole environment",
            hint="Pass --project with that name.",
        )
    _refuse_other_env(saved, opts)
    if opts.at is not None:
        raise BayError(
            f"plan {saved.get('plan_id')} covers the whole environment, and --at names the "
            "commit of one project",
            hint="Leave --at out, or plan one project with --project <name> --at <commit>.",
        )
    again = PlanOptions(
        env=str(saved["env"]),
        read_running=opts.read_running or bool(saved["running"].get("checked")),
        box_check=opts.box_check or bool(saved.get("box_checked")),
        allow_unsupported=opts.allow_unsupported,
        data=opts.data or saved_data_mode(saved),
        force_code=opts.force_code or saved_force_code(saved),
    )
    ats = {p["name"]: p["wanted"]["commit"] for p in saved["projects"] if p["wanted"]["commit"]}
    fresh = make_env_plan(
        cx,
        again,
        ats=ats,
        cwd=cwd,
        read_receipts=read_receipts,
        check_box=check_box,
        keep_compiled=keep_compiled,
    )
    _absorb_migration(cx, saved, fresh)
    fresh["stale"] = stale_reasons(saved, fresh)
    decide(fresh)
    return fresh


# ── Human output ────────────────────────────────────────────────────────────


def render(plan: Mapping[str, Any]) -> str:
    def short(sha: Any) -> str:
        return str(sha)[:12] if sha else "none"

    w, p, r = plan["wanted"], plan["pinned"], plan["running"]
    running = "  RUNNING " + (
        f"receipt {short(r['receipt_sha256'])}"
        if r["checked"] and r["receipt_sha256"]
        else "no receipt"
        if r["checked"]
        else "not read"
    )
    if plan.get("projects") is not None:
        scope = (
            "routes only, no project"
            if not plan["projects"] and plan.get("box_env")
            else f"whole environment, {len(plan['projects'])} projects"
        )
        lines = [
            f"plan {plan['plan_id']}  {plan['env']} ({scope}) "
            f"-> box environment {plan['box_env']}",
        ]
        for proj in plan["projects"]:
            pw = proj["wanted"]
            lines.append(
                f"  {proj['name']}: WANTED {short(pw['commit'])}"
                f"{' (uncommitted changes ignored)' if pw['dirty'] else ''}, "
                f"PINNED {short(proj['pinned']['commit'])}, box {proj['box']}"
            )
        lines += [running, ""]
    else:
        lines = [
            f"plan {plan['plan_id']}  {plan['project']} {plan['env']} -> box {plan['box']} "
            f"({plan['box_env']})",
            f"  WANTED  {short(w['commit'])}"
            f"{' (uncommitted changes ignored)' if w['dirty'] else ''}",
            f"  PINNED  {short(p['commit'])}",
            running,
            "",
        ]
    if plan["steps"]:
        rows = [("STEP", "FROM", "RISK", "ACTION", "PROJECT", "WHAT", "WHY")]
        for s in plan["steps"]:
            what = s["kind"] + " " + (s["resource"] or s["container"] or "")
            if s["kind"] in ("volume", "database", "database_user", "secret") and s["container"]:
                what += f" ({s['container']})"
            rows.append(
                (
                    s["id"],
                    s.get("source", "compile"),
                    s["risk"],
                    s["action"],
                    s.get("project") or "-",
                    what,
                    s["reason"],
                )
            )
        widths = [max(len(row[i]) for row in rows) for i in range(6)]
        for row in rows:
            lines.append(
                "  " + "  ".join(row[i].ljust(widths[i]) for i in range(6)) + "  " + row[6]
            )
    else:
        lines.append("  no changes")
    prediction = plan.get("box_prediction") or {}
    if plan.get("box_checked") and prediction.get("containers"):
        counts: dict[str, int] = {}
        for c in prediction["containers"]:
            counts[c["action"]] = counts.get(c["action"], 0) + 1
        lines.append(
            "box prediction: "
            + ", ".join(f"{n} {a}" for a, n in sorted(counts.items()))
        )
    for b in plan["blockers"]:
        lines.append(f"blocked: {b}")
    for s in plan.get("stale") or []:
        lines.append(f"stale: {s}")
    for n in plan["notes"]:
        lines.append(f"note: {n}")
    if plan.get("approval"):
        lines.append(f"approved: {plan['approval'].get('reason')}")
    verdict = plan["verdict"]
    tail = {
        "auto": "bay up may apply it",
        "approve": f'run `bay approve {plan["plan_id"]} --reason "<why>"`, then bay up',
        "blocked": "fix the blockers above",
        "stale": "run bay plan again",
    }[verdict]
    lines.append(f"verdict: {verdict} (exit {plan['exit_code']}); {tail}")
    return "\n".join(lines)
