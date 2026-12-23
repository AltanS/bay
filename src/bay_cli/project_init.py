"""``bay init``: register an app repo in the fleet, and draft its bay.toml when it has none.

Two cases, told apart by the file at the target path (``bay.toml`` at the repo
root, or ``--toml-path``):

* No bay.toml there: draft one and register the app (the rest of this note).
* A bay.toml there: validate it, register the app and leave the file
  byte-for-byte as it is (since 2.26.0). The name, the fleet and the boxes
  come from the file. See :func:`_register_existing`.

The draft is a starting point, never a guess presented as fact. It reads
three hints from the repo:

* ``Dockerfile``: ``EXPOSE <port>`` gives the port. Without a Dockerfile the
  draft says so in a comment (the file builds ``./Dockerfile`` by default).
* ``package.json``: port 3000, and ``npm start`` as a commented command when
  a start script exists.
* ``pyproject.toml``: port 8000.

``access.mode`` is ``public``. There is one ``[deploy.<primary env>]`` table
with the box and domain from ``bay.fleet.toml`` unless ``--box`` and
``--domain`` say otherwise.
"""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bay_cli import bay_toml, gitrepo, layout, lockfile, reposource
from bay_cli.context import Context
from bay_cli.errors import BayError, ErrorCode
from bay_cli.fleet import PROJECTS_DIR

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_EXPOSE_RE = re.compile(r"^\s*EXPOSE\s+(\d+)", re.IGNORECASE | re.MULTILINE)


@dataclass
class Hints:
    port: int
    command: str | None
    dockerfile: bool
    source: str


def detect(repo: Path) -> Hints:
    dockerfile = repo / "Dockerfile"
    expose = None
    if dockerfile.is_file():
        match = _EXPOSE_RE.search(dockerfile.read_text(errors="replace"))
        if match:
            expose = int(match.group(1))
    command = None
    port, source = 8080, "default"
    package = repo / "package.json"
    if package.is_file():
        port, source = 3000, "package.json"
        try:
            data = json.loads(package.read_text())
        except ValueError:
            data = {}
        if isinstance(data, dict) and isinstance(data.get("scripts"), dict):
            if "start" in data["scripts"]:
                command = "npm start"
    elif (repo / "pyproject.toml").is_file():
        port, source = 8000, "pyproject.toml"
    if expose is not None:
        port, source = expose, "Dockerfile EXPOSE"
    return Hints(port=port, command=command, dockerfile=dockerfile.is_file(), source=source)


def default_name(repo: Path) -> str:
    name = re.sub(r"[^a-z0-9-]+", "-", repo.name.lower()).strip("-")
    return name or "app"


def draft(*, name: str, fleet_name: str, env: str, box: str, domain: str, hints: Hints) -> str:
    lines = [
        "# Drafted by bay init. Check every value, then commit this file.",
        "# Reference: docs/bay-toml.md in the Bay repo.",
        f'name = "{name}"',
        f'fleet = "{fleet_name}"',
        f"port = {hints.port}                    # from {hints.source}",
    ]
    if hints.command:
        lines.append(f'# command = "{hints.command}"   # default: the image CMD')
    if not hints.dockerfile:
        lines.append(
            '# No Dockerfile found. Add one, or set image = "<image>" on a line above [access].'
        )
    lines += [
        "",
        "[access]",
        'mode = "public"               # public | tailnet | internal',
        "",
        f"[deploy.{env}]",
        f'box = "{box}"',
        f'domain = "{domain}"',
        "",
    ]
    return "\n".join(lines)


def existing_identity(repo: Path, toml_path: str | None = None) -> tuple[str, str] | None:
    """``(name, fleet)`` of the bay.toml at the target path, or None when there is none.

    The file must be valid: a syntax error or a rule problem raises BayError
    and nothing is written. The command uses the ``fleet`` value to pick the
    fleet before it loads one.
    """
    top = gitrepo._out(repo, "rev-parse", "--show-toplevel") if gitrepo.is_repo(repo) else None
    toml_file = (Path(top) if top else repo) / _toml_rel(toml_path)
    if not toml_file.exists():
        return None
    doc = _read_existing(toml_file)
    return str(doc["name"]), str(doc["fleet"])


def _read_existing(toml_file: Path) -> dict[str, Any]:
    """Load and validate an existing bay.toml. Raise one error that lists every problem."""
    try:
        doc = bay_toml.load(toml_file)
    except bay_toml.BayTomlError as exc:
        problems = [f"{toml_file}: {exc}"]
    else:
        problems = [str(v) for v in bay_toml.validate(doc)]
        if not problems:
            return doc
    raise BayError(
        f"{toml_file} is not a valid bay.toml:\n  " + "\n  ".join(problems),
        code=ErrorCode.VALIDATION_ERROR,
        hint="Fix the file (bay toml validate <path>), then run bay init again. "
        "Nothing was written.",
    )


def init_project(
    cx: Context,
    repo: Path,
    *,
    name: str | None = None,
    box: str | None = None,
    domain: str | None = None,
    toml_path: str | None = None,
    local: bool = False,
) -> dict[str, Any]:
    """Register the app in the fleet: write ``projects/<name>/bay.lock``, commit the fleet.

    ``toml_path`` is relative to the repo root (a monorepo keeps one bay.toml
    per app). By default it is ``bay.toml`` at the repo root. The lock
    records ``repo`` (the origin URL, with no token or password in it) and
    ``toml_path``.

    With ``local=True``, a repo with no ``origin`` remote is still accepted:
    the lock records its local ``file://`` URI with a warning so a user can
    test Bay locally without pushing to a remote first.

    With no file at that path, draft one and write it (``drafted`` is true).
    With a file there, read it, change nothing in it and register what it
    says (``drafted`` is false). The name then comes from the file.
    """
    from bay_cli.plan import load_fleet_doc

    if not gitrepo.is_repo(repo):
        raise BayError(f"{repo} is not a git repo", hint="Run bay init inside the app repo.")
    top = gitrepo._out(repo, "rev-parse", "--show-toplevel")
    root = Path(top) if top else repo
    rel = _toml_rel(toml_path)
    toml_file = root / rel
    existing: dict[str, Any] | None = None
    if toml_file.exists():
        existing = _read_existing(toml_file)
        _check_existing_args(existing, name=name, box=box, domain=domain)
    if not gitrepo.is_repo(cx.fleet_root) or gitrepo.head(cx.fleet_root) is None:
        raise BayError(f"the fleet {cx.fleet_root} is not a git repo with a commit")
    repo_url = gitrepo.remote_url(root)
    used_local = False
    local_warnings: list[str] = []
    if repo_url is None:
        if not local:
            raise BayError(
                f"{root} has no origin remote",
                hint="Bay finds the repo by its origin URL. Give the repo an origin remote "
                "and push it, or pass --local to register a local-only repo, then run bay init again.",
            )
        repo_url = root.resolve().as_uri()
        used_local = True
        local_warnings.append(
            f"no origin remote: recorded local path {repo_url} in the lock "
            "(this machine only; add an origin remote before deploying from another machine)"
        )
    else:
        # The lock is committed and pushed: a token in the origin URL stays out of it.
        clean = reposource.strip_credentials(repo_url)
        if clean != repo_url:
            repo_url = clean
            local_warnings.append(reposource.CREDENTIALS_LEFT_OUT)

    layout.ensure_for_write(cx.fleet_root)
    fleet_doc = load_fleet_doc(cx)
    if existing is not None:
        project = str(existing["name"])
        if existing["fleet"] != fleet_doc["name"]:
            raise BayError(
                f"{toml_file} names the fleet {existing['fleet']}, "
                f"but the selected fleet is {fleet_doc['name']}",
                code=ErrorCode.CONFLICT,
                hint=f"Change the fleet line of bay.toml to {fleet_doc['name']}, "
                "or select the fleet it names (--fleet <path> before the verb).",
            )
    else:
        project = name or default_name(toml_file.parent if toml_path else root)
    if not _NAME_RE.match(project):
        raise BayError(
            f"name {project} must use only a-z, 0-9 and -, and start with a letter or digit",
            hint="Change name in bay.toml." if existing is not None else "Pass --name.",
        )
    lock_file = lockfile.lock_path(cx.fleet_root, project)
    if lock_file.exists() or (cx.fleet_root / PROJECTS_DIR / project).exists():
        if existing is not None:
            raise BayError(
                f"project {project} is already registered in fleet {fleet_doc['name']}",
                code=ErrorCode.CONFLICT,
                hint="Nothing to do. Run bay plan to check it.",
            )
        raise BayError(
            f"project {project} already exists in fleet {fleet_doc['name']}",
            code=ErrorCode.CONFLICT,
            hint="A name never changes. Pick another name with --name.",
        )

    if existing is not None:
        return _register_existing(
            cx,
            fleet_doc,
            existing,
            root=root,
            rel=rel,
            repo_url=repo_url,
            lock_file=lock_file,
            used_local=used_local,
            extra_warnings=local_warnings,
        )

    boxes = fleet_doc.get("boxes") or {}
    chosen_box = box or str(fleet_doc["default_box"])
    if chosen_box not in boxes:
        raise BayError(
            f"box {chosen_box} is not in bay.fleet.toml", hint="Boxes: " + ", ".join(sorted(boxes))
        )
    env = str(fleet_doc.get("primary_env", "production"))
    chosen_domain = domain or f"{project}.{fleet_doc['default_domain']}"
    # The Dockerfile sits at the repo root, the default build context.
    hints = detect(root)
    text = draft(
        name=project,
        fleet_name=str(fleet_doc["name"]),
        env=env,
        box=chosen_box,
        domain=chosen_domain,
        hints=hints,
    )
    doc = tomllib.loads(text)
    problems = bay_toml.validate(doc)
    if problems:
        raise BayError("the draft is not valid:\n  " + "\n  ".join(str(v) for v in problems))

    raw = lockfile.new_lock(project, repo=repo_url, toml_path=rel)
    toml_file.parent.mkdir(parents=True, exist_ok=True)
    toml_file.write_text(text)
    lockfile.write(lock_file, raw)
    fleet_commit = _commit_lock(cx, lock_file, project)
    warnings: list[str] = list(local_warnings)
    if not hints.dockerfile:
        warnings.append("no Dockerfile: add one, or set image in bay.toml")
    return {
        "project": project,
        "fleet": fleet_doc["name"],
        "bay_toml": str(toml_file),
        "lock": str(lock_file),
        "repo": repo_url,
        "toml_path": rel,
        "fleet_commit": fleet_commit,
        "drafted": True,
        "local": used_local,
        "env": env,
        "box": chosen_box,
        "domain": chosen_domain,
        "warnings": warnings,
    }


def _check_existing_args(
    doc: dict[str, Any], *, name: str | None, box: str | None, domain: str | None
) -> None:
    """With a bay.toml in place, the file decides: refuse an option that tries to."""
    if name is not None and name != doc["name"]:
        raise BayError(
            f"--name {name} does not match name = \"{doc['name']}\" in bay.toml",
            code=ErrorCode.CONFLICT,
            hint="The name comes from bay.toml. Drop --name, or change the file.",
        )
    if box is not None or domain is not None:
        flags = " and ".join(f for f, v in (("--box", box), ("--domain", domain)) if v is not None)
        raise BayError(
            f"{flags} only fill a new draft, and bay.toml exists",
            hint="Edit the box and domain in bay.toml instead.",
        )


def _commit_lock(cx: Context, lock_file: Path, project: str) -> str:
    try:
        return gitrepo.commit_paths(cx.fleet_root, [lock_file], f"bay: init {project}")
    except gitrepo.GitError as exc:
        raise BayError(f"cannot commit the fleet repo: {exc}") from None


def _register_existing(
    cx: Context,
    fleet_doc: dict[str, Any],
    doc: dict[str, Any],
    *,
    root: Path,
    rel: str,
    repo_url: str,
    lock_file: Path,
    used_local: bool = False,
    extra_warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Write the lock for a bay.toml that is already there. The file is never touched."""
    project = str(doc["name"])
    lockfile.write(lock_file, lockfile.new_lock(project, repo=repo_url, toml_path=rel))
    fleet_commit = _commit_lock(cx, lock_file, project)
    warnings: list[str] = list(extra_warnings or [])
    if not gitrepo.is_tracked(root, rel) or gitrepo.path_dirty(root, rel):
        warnings.append(
            f"{rel} is untracked or has uncommitted changes: bay plan reads the committed "
            "file, so commit and push it"
        )
    boxes = fleet_doc.get("boxes") or {}
    for env, table in (doc.get("deploy") or {}).items():
        named = table.get("box") if isinstance(table, dict) else None
        if isinstance(named, str) and named not in boxes:
            warnings.append(
                f"[deploy.{env}] names the box {named}, which is not in bay.fleet.toml: "
                "bay plan will refuse it"
            )
    return {
        "project": project,
        "fleet": fleet_doc["name"],
        "bay_toml": str(root / rel),
        "lock": str(lock_file),
        "repo": repo_url,
        "toml_path": rel,
        "fleet_commit": fleet_commit,
        "drafted": False,
        "local": used_local,
        "env": None,
        "box": None,
        "domain": None,
        "warnings": warnings,
    }


def _toml_rel(toml_path: str | None) -> str:
    """The bay.toml path relative to the repo root: ``toml_path``, else ``bay.toml``."""
    if toml_path is None:
        return "bay.toml"
    rel = Path(toml_path)
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        raise BayError(
            f"--toml-path {toml_path} must be a path inside the repo, relative to its root",
            hint="For example services/api/bay.toml.",
        )
    return rel.as_posix()
