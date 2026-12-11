"""Fleet inputs for ``bay compile``: the fleet file, lockfiles and project files.

A fleet repo holds:

``bay.fleet.toml``
    Hand-edited by the operator: fleet name, defaults, boxes, shared resources.
    ``format = 2`` says the fleet uses one folder per project. A CLI refuses
    a format newer than it knows (:data:`FLEET_FORMAT`).
``projects/<name>/bay.lock``
    Owned by the CLI (written by ``bay up``). Pins the repo, the commit, the
    box per environment and the adopted data names. JSON, version 2. The old
    flat form ``projects/<name>.lock`` is moved here by
    :func:`bay_cli.layout.migrate`.
``projects/<name>/bay.toml``
    Apps that live in the fleet (gatus, beszel), with the files they mount
    beside them. A repo project has only its ``bay.lock`` here.

This module only reads. It never opens anything under ``group_vars/<env>/``
(the encrypted secrets), and it reads ``group_vars/all/*.yml`` only to learn
which ``services:``/``accessories:`` keys an operator maintains by hand, and
whether a hand file still defines ``tailnet_proxies``.
"""

from __future__ import annotations

import json
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bay_cli import bay_toml
from bay_cli.bay_toml import Violation

FLEET_FILE = "bay.fleet.toml"
PROJECTS_DIR = "projects"
#: The fleet's config files; a directory mount of an adopted path lists it.
FILES_DIR = "files"
#: The lock of a project: ``projects/<name>/bay.lock``.
LOCK_FILE = "bay.lock"
#: The old flat lock ``projects/<name>.lock`` (format 1).
LOCK_SUFFIX = ".lock"
LOCK_VERSION = 2
#: The newest ``format`` of bay.fleet.toml this CLI knows. No key means 1.
FLEET_FORMAT = 2
#: ``from = "fleet:<path>"`` mounts ``<fleet>/files/<path>``.
FLEET_PREFIX = "fleet:"

_SCHEMAS = Path(__file__).parent / "schemas"
FLEET_SCHEMA_PATH = _SCHEMAS / "bay_fleet.schema.json"
LOCK_SCHEMA_PATH = _SCHEMAS / "bay_lock.schema.json"

#: The file `bay compile` writes, relative to the fleet root.
GENERATED_SERVICES = Path("group_vars") / "all" / "services.yml"


class FleetError(Exception):
    """One or more fleet inputs are invalid. ``lines`` holds one message each."""

    def __init__(self, lines: list[str]) -> None:
        super().__init__("\n".join(lines))
        self.lines = lines


# ── Lockfile ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class LockEnv:
    """One environment of a lockfile: the pinned box and the adopted names."""

    box: str | None = None
    database: str | None = None
    role: str | None = None
    volumes: dict[str, str] = field(default_factory=dict)
    containers: dict[str, str] = field(default_factory=dict)
    images: dict[str, str] = field(default_factory=dict)
    #: ``from`` path in bay.toml -> today's path under config/ and files/.
    files: dict[str, str] = field(default_factory=dict)
    #: Set by ``bay rollback``: a push builds but does not deploy (docs/plan.md).
    frozen: bool = False


@dataclass(frozen=True)
class Lock:
    """``projects/<name>/bay.lock``.

    It names no path on this machine. A repo project's bay.toml is read from
    the checkout you stand in or from the fleet's repo cache
    (:mod:`bay_cli.reposource`), at ``commit``.
    """

    path: Path
    name: str
    repo: str | None
    commit: str | None
    toml_path: str
    envs: dict[str, LockEnv]

    def env(self, env: str) -> LockEnv:
        return self.envs.get(env, LockEnv())


#: The addresses the access gateway keeps in vpn_allowed_ips next to the
#: fleet [tailnet] allowlist, for health checks from the box itself.
LOOPBACK_ALLOWED = ("127.0.0.1", "::1")


def tailnet_allowlist(fleet_root: Path) -> list[str] | None:
    """``tailnet_allowlist`` of the compiled services file, or None when it has none."""
    import yaml

    try:
        data = yaml.safe_load((fleet_root / GENERATED_SERVICES).read_text())
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    allow = data.get("tailnet_allowlist") if isinstance(data, Mapping) else None
    return [str(ip) for ip in allow] if isinstance(allow, list) else None


def enforced_vpn_allowed_ips(fleet_root: Path, group_vars_ips: Any) -> list[str]:
    """The list the vpn-only IPAllowList enforces, as roles/access_gateway resolves it.

    With a compiled ``tailnet_allowlist``: loopback, then the allowlist (it
    replaces ``vpn_allowed_ips`` from group_vars). Without one: the
    group_vars list. The Headscale range the gateway appends is not added.
    """
    allow = tailnet_allowlist(fleet_root)
    if allow is None:
        if isinstance(group_vars_ips, str):
            return [group_vars_ips]
        return [str(ip) for ip in group_vars_ips or []]
    return [*LOOPBACK_ALLOWED, *(ip for ip in allow if ip not in LOOPBACK_ALLOWED)]


def lock_file(fleet_root: Path, name: str) -> Path:
    """``<fleet>/projects/<name>/bay.lock``."""
    return fleet_root / PROJECTS_DIR / name / LOCK_FILE


def flat_lock_file(fleet_root: Path, name: str) -> Path:
    """The old form ``<fleet>/projects/<name>.lock``."""
    return fleet_root / PROJECTS_DIR / f"{name}{LOCK_SUFFIX}"


def upgrade_lock(raw: Any) -> Any:
    """A version 1 lock as version 2, in memory: ``local_path`` is dropped.

    Anything else is returned as it is (the schema check reports it).
    """
    if isinstance(raw, dict) and raw.get("lock_version") == 1:
        raw = {k: v for k, v in raw.items() if k != "local_path"}
        raw["lock_version"] = LOCK_VERSION
    return raw


def newer_lock_version(raw: Any) -> int | None:
    """The ``lock_version`` of a raw lock when it is higher than :data:`LOCK_VERSION`."""
    found = raw.get("lock_version") if isinstance(raw, dict) else None
    if isinstance(found, int) and not isinstance(found, bool) and found > LOCK_VERSION:
        return found
    return None


def lock_version_message(rel: str, found: int) -> str:
    return (
        f"{rel}: lock_version: is {found}, but this Bay knows up to {LOCK_VERSION}; "
        "run `bay self update`"
    )


class LockTooNew(ValueError):
    """A lock with a ``lock_version`` this Bay does not know: a newer Bay wrote it."""

    def __init__(self, path: Path | str, found: int) -> None:
        super().__init__(lock_version_message(str(path), found))
        self.found = found


def load_lock(path: Path, fleet_root: Path) -> Lock:
    """Read and check one ``projects/<name>/bay.lock``. Raise FleetError on any problem."""
    rel = _rel(path, fleet_root)
    try:
        raw = upgrade_lock(json.loads(path.read_text()))
    except OSError as exc:
        raise FleetError([f"{rel}: cannot read the file ({exc.strerror})"]) from exc
    except json.JSONDecodeError as exc:
        raise FleetError([f"{rel}: not valid JSON: {exc}"]) from exc
    found = newer_lock_version(raw)
    if found is not None:
        raise FleetError([lock_version_message(rel, found)])
    problems = sorted(set(bay_toml.schema_violations_for(raw, LOCK_SCHEMA_PATH)))
    if problems:
        raise FleetError([f"{rel}: {v}" for v in problems])
    stem = path.parent.name
    if raw["name"] != stem:
        raise FleetError([f"{rel}: name: is {raw['name']}, but the folder is named {stem}"])

    envs: dict[str, LockEnv] = {}
    for env, body in raw.get("envs", {}).items():
        adopted = body.get("adopted", {})
        envs[env] = LockEnv(
            box=body.get("box"),
            database=adopted.get("database"),
            role=adopted.get("role"),
            volumes=dict(adopted.get("volumes", {})),
            containers=dict(adopted.get("containers", {})),
            images=dict(adopted.get("images", {})),
            files=dict(adopted.get("files", {})),
            frozen=body.get("frozen") is True,
        )
    return Lock(
        path=path,
        name=raw["name"],
        repo=raw.get("repo"),
        commit=raw.get("commit"),
        toml_path=raw.get("toml_path", "bay.toml"),
        envs=envs,
    )


# ── Fleet file ──────────────────────────────────────────────────────────────


def validate_fleet(doc: dict[str, Any]) -> list[Violation]:
    """Every violation in a parsed bay.fleet.toml, sorted."""
    found = set(bay_toml.schema_violations_for(doc, FLEET_SCHEMA_PATH))
    boxes = doc.get("boxes") if isinstance(doc.get("boxes"), dict) else {}
    box_names = tuple(sorted(boxes)) if boxes else None
    default_box = doc.get("default_box")
    if isinstance(default_box, str) and boxes and default_box not in boxes:
        found.add(
            Violation(
                "default_box",
                f"there is no [boxes.{default_box}]",
                validator="rule",
                allowed=box_names,
            )
        )
    raw_resources = doc.get("resources")
    resources: dict[str, Any] = raw_resources if isinstance(raw_resources, dict) else {}
    for key, res in resources.items():
        if not isinstance(res, dict):
            continue
        placed = res.get("box", default_box)
        for box in placed if isinstance(placed, list) else [placed]:
            if isinstance(box, str) and boxes and box not in boxes:
                found.add(
                    Violation(
                        f"resources.{key}.box",
                        f"there is no [boxes.{box}]",
                        validator="rule",
                        allowed=box_names,
                    )
                )
        if "expose" in res and "port" not in res:
            found.add(
                Violation(
                    f"resources.{key}.port",
                    "is required when expose is set",
                    validator="rule",
                )
            )
    return sorted(found)


def validate_fleet_file(path: str | Path) -> list[Violation]:
    """Load and validate one standalone bay.fleet.toml file."""
    try:
        doc = bay_toml.load(path)
    except bay_toml.BayTomlError as exc:
        return [Violation(str(path), str(exc), validator=exc.kind)]
    problems = list(validate_fleet(doc))
    found = fleet_format(doc)
    if found > FLEET_FORMAT:
        problems.append(
            Violation(
                "format",
                f"is {found}, but this Bay knows formats up to {FLEET_FORMAT}; "
                "run `bay self update`",
                validator="maximum",
                expected=f"<= {FLEET_FORMAT}",
            )
        )
    boxes = doc.get("boxes") if isinstance(doc.get("boxes"), dict) else {}
    box_names = tuple(sorted(boxes)) if boxes else None
    raw_tailnet = doc.get("tailnet")
    if isinstance(raw_tailnet, dict):
        ingress_box = raw_tailnet.get("ingress_box")
        if isinstance(ingress_box, str) and boxes and ingress_box not in boxes:
            problems.append(
                Violation(
                    "tailnet.ingress_box",
                    f"there is no [boxes.{ingress_box}]",
                    validator="rule",
                    allowed=box_names,
                )
            )
        routes = raw_tailnet.get("routes")
        if isinstance(routes, dict) and routes:
            if not ingress_box:
                problems.append(
                    Violation(
                        "tailnet.ingress_box",
                        "is required when [tailnet.routes] is set",
                        validator="rule",
                        allowed=box_names,
                    )
                )
            if not raw_tailnet.get("cert_domain"):
                problems.append(
                    Violation(
                        "tailnet.cert_domain",
                        "is required when [tailnet.routes] is set",
                        validator="rule",
                    )
                )
    return sorted(set(problems))


def load_fleet_file(fleet_root: Path) -> dict[str, Any]:
    path = fleet_root / FLEET_FILE
    if not path.is_file():
        raise FleetError([f"{FLEET_FILE}: not found in {fleet_root}"])
    try:
        doc = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as exc:
        raise FleetError([f"{FLEET_FILE}: the file is not valid TOML: {exc}"]) from exc
    problems = validate_fleet(doc)
    if problems:
        raise FleetError([f"{FLEET_FILE}: {v}" for v in problems])
    found = fleet_format(doc)
    if found > FLEET_FORMAT:
        raise FleetError(
            [
                f"{FLEET_FILE}: format: is {found}, but this Bay knows formats up to "
                f"{FLEET_FORMAT}; run `bay self update`"
            ]
        )
    return doc


def fleet_format(doc: Mapping[str, Any]) -> int:
    """The ``format`` of a parsed bay.fleet.toml. No key means 1."""
    value = doc.get("format", 1)
    return value if isinstance(value, int) and not isinstance(value, bool) else 1


# ── Projects ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Project:
    """One project as the compiler sees it: its bay.toml plus its lockfile."""

    name: str
    doc: dict[str, Any]
    toml_file: Path
    repo_root: Path
    lock: Lock | None

    @property
    def repo(self) -> str | None:
        return self.lock.repo if self.lock else None

    def lock_env(self, env: str) -> LockEnv:
        return self.lock.env(env) if self.lock else LockEnv()


@dataclass(frozen=True)
class FleetInputs:
    """Everything ``bay compile`` reads, already loaded and checked."""

    root: Path
    fleet: dict[str, Any]
    projects: dict[str, Project]
    #: ``services``/``accessories`` key -> the hand-maintained file that defines it.
    hand_keys: dict[str, str]
    #: The hand-maintained ``group_vars/all`` file that still defines
    #: ``tailnet_proxies`` (the form ``[tailnet.routes]`` replaces), or None.
    hand_tailnet: str | None = None


def load_inputs(
    fleet_root: Path,
    *,
    output: Path | None = None,
    checkouts: Mapping[str, Path] | None = None,
) -> FleetInputs:
    """Load the fleet file, every lockfile and every project bay.toml.

    ``output`` is the generated file; it is skipped when scanning
    ``group_vars/all`` for hand-maintained keys. ``checkouts`` maps a repo
    project (one with no ``projects/<name>/bay.toml``) to the directory that
    holds its repo files; ``bay plan`` passes the files it extracted at the
    pinned commit. All problems are collected and raised together as one
    FleetError.
    """
    errors: list[str] = []
    fleet: dict[str, Any] = {}
    try:
        fleet = load_fleet_file(fleet_root)
    except FleetError as exc:
        errors.extend(exc.lines)

    projects_dir = fleet_root / PROJECTS_DIR
    for flat in sorted(projects_dir.glob(f"*{LOCK_SUFFIX}")):
        errors.append(
            f"{_rel(flat, fleet_root)}: a lock in the old place; it belongs in "
            f"{PROJECTS_DIR}/{flat.stem}/{LOCK_FILE} (bay up or bay compile moves it)"
        )
    locks: dict[str, Lock] = {}
    for path in sorted(projects_dir.glob(f"*/{LOCK_FILE}")):
        try:
            loaded = load_lock(path, fleet_root)
        except FleetError as exc:
            errors.extend(exc.lines)
            continue
        locks[loaded.name] = loaded

    local_dirs = {p.parent.name: p for p in sorted(projects_dir.glob("*/bay.toml"))}
    projects: dict[str, Project] = {}
    for name in sorted(set(locks) | set(local_dirs)):
        lock = locks.get(name)
        in_fleet = local_dirs.get(name)
        checkout = (checkouts or {}).get(name)
        if in_fleet is not None:
            repo_root = in_fleet.parent
            toml_file = in_fleet
        elif checkout is not None:
            assert lock is not None
            repo_root = checkout
            toml_file = repo_root / lock.toml_path
        else:
            assert lock is not None
            what = (
                f"its repo {lock.repo} is not read here (bay compile and bay plan read it "
                "at the pinned commit)"
                if lock.repo
                else "the lock names no repo"
            )
            errors.append(
                f"{_rel(lock.path, fleet_root)}: there is no {PROJECTS_DIR}/{name}/bay.toml "
                f"and {what}"
            )
            continue
        project = _load_project(name, toml_file, repo_root, lock, fleet, fleet_root, errors)
        if project is not None:
            projects[name] = project

    hand_keys, hand_tailnet = _hand_keys(fleet_root, output, errors)
    if errors:
        raise FleetError(errors)
    return FleetInputs(
        root=fleet_root,
        fleet=fleet,
        projects=projects,
        hand_keys=hand_keys,
        hand_tailnet=hand_tailnet,
    )


def _load_project(
    name: str,
    toml_file: Path,
    repo_root: Path,
    lock: Lock | None,
    fleet: dict[str, Any],
    fleet_root: Path,
    errors: list[str],
) -> Project | None:
    rel = _rel(toml_file, fleet_root)
    try:
        doc = bay_toml.load(toml_file)
    except bay_toml.BayTomlError as exc:
        errors.append(f"{rel}: {exc}")
        return None
    problems = bay_toml.validate(doc, fleet_defaults=fleet.get("defaults", {}))
    if problems:
        errors.extend(f"{rel}: {v}" for v in problems)
        return None
    if doc["name"] != name:
        errors.append(f"{rel}: name: is {doc['name']}, but the fleet knows it as {name}")
        return None
    if fleet.get("name") and doc["fleet"] != fleet["name"]:
        errors.append(f"{rel}: fleet: is {doc['fleet']}, but this fleet is {fleet['name']}")
        return None
    if lock is not None:
        for env in sorted(set(lock.envs) - set(doc["deploy"])):
            errors.append(
                f"{_rel(lock.path, fleet_root)}: envs.{env}: bay.toml has no "
                f"[deploy.{env}]; remove the environment from the lockfile on purpose"
            )
    return Project(name=name, doc=doc, toml_file=toml_file, repo_root=repo_root, lock=lock)


def _hand_keys(
    fleet_root: Path, output: Path | None, errors: list[str]
) -> tuple[dict[str, str], str | None]:
    """Hand-maintained ``services``/``accessories`` keys, and the file with ``tailnet_proxies``."""
    import yaml

    class Loader(yaml.SafeLoader):
        """Reads ``!vault`` and any other tag as None instead of failing."""

    def _ignore(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> None:
        return None

    Loader.add_multi_constructor("!", _ignore)

    keys: dict[str, str] = {}
    tailnet: str | None = None
    all_dir = fleet_root / "group_vars" / "all"
    skip = {(fleet_root / GENERATED_SERVICES).resolve()}
    if output is not None:
        skip.add(output.resolve())
    files = sorted([*all_dir.glob("*.yml"), *all_dir.glob("*.yaml")])
    for path in files:
        if path.resolve() in skip:
            continue
        try:
            data = yaml.load(path.read_text(), Loader=Loader)  # noqa: S506 (safe subclass)
        except (OSError, yaml.YAMLError) as exc:
            errors.append(f"{_rel(path, fleet_root)}: cannot read the file: {exc}")
            continue
        if not isinstance(data, dict):
            continue
        for top in ("services", "accessories"):
            block = data.get(top)
            if isinstance(block, dict):
                for key in block:
                    keys.setdefault(str(key), _rel(path, fleet_root))
        if data.get("tailnet_proxies") and tailnet is None:
            tailnet = _rel(path, fleet_root)
    return keys, tailnet


def _rel(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)
