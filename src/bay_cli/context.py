"""The Context object: every path a command needs, resolved once.

A command used to find the project on its own, which scattered 100+ copies of
"where is the project?" through the CLI.
Now the CLI builds one :class:`Context` in :meth:`Context.resolve` and every
command and helper receives it as a parameter (commands get it from
``typer.Context.obj`` through :func:`context_from`).

Vocabulary:

``fleet_root``
    The directory holding ``group_vars/``, ``hosts/`` and ``.vault_pass``:
    the fleet repo.
``framework_root``
    The Bay framework checkout (playbooks, ``version.yml``). The CLI is
    installed once per machine from that checkout, so it is the repo this very
    package runs from.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from bay_cli.errors import (
    REASON_FLEET_AMBIGUOUS,
    REASON_NO_FLEET,
    BayError,
    FleetSelectionError,
)

if TYPE_CHECKING:
    import typer

#: Environment variable naming the fleet directory (discovery step 2).
FLEET_ENV = "BAY_FLEET"
#: Environment variable choosing one fleet under ``~/.config/bay/fleets``.
FLEET_NAME_ENV = "BAY_FLEET_NAME"

# Where the CLI keeps the fleets it manages (discovery step 3).
_FLEETS_DIR = Path(".config") / "bay" / "fleets"

#: A fleet name: the rule of ``bay fleet init`` and of the fleet schema. It is one
#: folder name, so a cloned app repo cannot select a folder outside the fleets root.
_FLEET_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
#: ``reason`` of a :class:`FleetSelectionError`: the name is not a fleet name.
REASON_FLEET_NAME = "fleet_name_invalid"

#: Where a Context came from. Shown by ``bay status`` and ``bay status --json``.
SOURCE_FLAG = "--fleet"
SOURCE_ENV = "BAY_FLEET"
SOURCE_BAY_TOML = "bay.toml"
SOURCE_FLEETS_DIR = "~/.config/bay/fleets"
SOURCE_CWD = "cwd"
#: Step 5a: the working directory, or a parent, holds ``bay.fleet.toml``.
SOURCE_FLEET_HERE = "the fleet folder you stand in"
#: Step 5b: exactly one fleet lives in the folder you stand in, or in a folder above it.
SOURCE_FLEET_ABOVE = "the only fleet nearby"

#: The file that marks a directory as a fleet. The same name as ``bay_cli.fleet.FLEET_FILE``.
_FLEET_MARKER = "bay.fleet.toml"


#: Per-fleet cache directory, inside the fleet repo and git-ignored. It holds
#: what Bay learns about this fleet's boxes (rig state, validate probes), so a
#: second fleet on the same machine never reads it.
CACHE_DIRNAME = ".bay-cache"


def cache_dir_for(fleet_root: Path) -> Path:
    """The cache directory of the fleet at ``fleet_root``."""
    return fleet_root / CACHE_DIRNAME


def package_root() -> Path:
    """The repo root of the running ``bay_cli`` package (``src/bay_cli/../..``)."""
    return Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Context:
    """Resolved locations for one CLI invocation. Build with :meth:`resolve`."""

    fleet_root: Path
    framework_root: Path
    source: str = SOURCE_FLAG

    # ── Derived locations ────────────────────────────────────────────────
    @property
    def group_vars(self) -> Path:
        return self.fleet_root / "group_vars"

    @property
    def hosts_dir(self) -> Path:
        return self.fleet_root / "hosts"

    @property
    def cache_dir(self) -> Path:
        """``<fleet>/.bay-cache``: caches of fleet state. Never shared between fleets."""
        return cache_dir_for(self.fleet_root)

    @property
    def vault_pass(self) -> Path:
        return self.fleet_root / ".vault_pass"

    @property
    def services_file(self) -> Path:
        return self.group_vars / "all" / "services.yml"

    @property
    def main_vars_file(self) -> Path:
        """``group_vars/all/main.yml``, the file that holds ``stack_name`` and friends."""
        return self.group_vars / "all" / "main.yml"

    # ── Helpers for paths that were repeated as literals ─────────────────
    def inventory(self, env: str) -> Path:
        """Inventory file for an environment: ``hosts/<env>``."""
        return self.hosts_dir / env

    def env_dir(self, env: str) -> Path:
        """``group_vars/<env>/`` (``env`` may be ``all`` or a region)."""
        return self.group_vars / env

    def env_file(self, env: str, name: str) -> Path:
        """``group_vars/<env>/<name>``, for example ``env_file("all", "main.yml")``."""
        return self.group_vars / env / name

    def secrets_file(self, env: str) -> Path:
        """Encrypted secrets for an environment: ``group_vars/<env>/secrets.yml``."""
        return self.group_vars / env / "secrets.yml"

    # ── Construction ─────────────────────────────────────────────────────
    @classmethod
    def for_fleet_root(
        cls,
        fleet_root: Path,
        framework_root: Path | None = None,
        *,
        source: str = SOURCE_FLAG,
    ) -> Context:
        """Build a Context for a known fleet directory.

        ``framework_root`` defaults to the running package's own repo.
        """
        return cls(
            fleet_root=fleet_root,
            framework_root=framework_root if framework_root is not None else package_root(),
            source=source,
        )

    @classmethod
    def resolve(cls, fleet: Path | None = None) -> Context:
        """Find the fleet and build the Context. The only place that does so.

        Discovery order:

        1. ``fleet``, the value of the global ``--fleet <path>`` option.
        2. The ``BAY_FLEET`` environment variable.
        3. The fleet that the nearest ``bay.toml`` (the working directory or a
           parent) names with ``fleet = "<name>"``, found at
           ``~/.config/bay/fleets/<name>``.
        4. ``~/.config/bay/fleets/<name>``, when ``BAY_FLEET_NAME`` is set.
        5. The fleet you stand in or live next to, in two parts:

           a. The nearest directory at or above the working directory that
              holds ``bay.fleet.toml``.
           b. Only if 5a found nothing: walk the working directory and its
              parents, nearest first. A directory whose direct children hold
              exactly one fleet gives that fleet. More than one is an error.
              The home directory, its parents, the filesystem root and
              ``~/.config/bay/fleets`` are never searched.

        A ``bay.toml`` that names a fleet which is not there stops at step 3
        with "not found". It never falls through to step 5.

        With none of these, raise a :class:`BayError` that lists the ways to
        pick a fleet. There is no walking up to a framework clone and no
        auto-pick of a lone fleet in ``~/.config/bay/fleets``.

        The framework root is always the repo this package runs from.
        """
        if fleet is not None:
            return cls._from_fleet_path(Path(fleet), SOURCE_FLAG)

        env_fleet = os.environ.get(FLEET_ENV)
        if env_fleet:
            return cls._from_fleet_path(Path(env_fleet), SOURCE_ENV)

        in_toml = _bay_toml_with_a_fleet(Path.cwd())
        if in_toml is not None:
            toml_file, name = in_toml
            return cls._from_fleet_path(
                fleet_dir_for_name(name, origin=str(toml_file)), SOURCE_BAY_TOML
            )

        named = _fleet_from_fleets_dir()
        if named is not None:
            return cls._from_fleet_path(named, SOURCE_FLEETS_DIR)

        nearby = cls._from_nearby_folders()
        if nearby is not None:
            return nearby

        raise FleetSelectionError(NO_FLEET_MESSAGE, reason=REASON_NO_FLEET, hint=NO_FLEET_HINT)

    @classmethod
    def _from_nearby_folders(cls) -> Context | None:
        """Discovery step 5: the fleet you stand in (5a), else the one next to a parent (5b)."""
        here = fleet_dir_above(Path.cwd())
        if here is not None:
            return cls._from_fleet_path(here, SOURCE_FLEET_HERE)
        above = fleet_in_folder_above(Path.cwd())
        if above is not None:
            return cls._from_fleet_path(above, SOURCE_FLEET_ABOVE)
        return None

    @classmethod
    def for_fleet_name(cls, name: str) -> Context:
        """The fleet ``~/.config/bay/fleets/<name>``, as ``BAY_FLEET_NAME=<name>`` would find it.

        Used when a bay.toml names its fleet (``fleet = "<name>"``) and no
        ``--fleet <path>`` was given.
        """
        return cls._from_fleet_path(
            fleet_dir_for_name(name, origin="the fleet of bay.toml"), SOURCE_FLEETS_DIR
        )

    @classmethod
    def _from_fleet_path(cls, path: Path, source: str) -> Context:
        fleet_root = path.expanduser().resolve()
        if not fleet_root.is_dir():
            raise BayError(
                f"fleet directory not found: {fleet_root} (from {source})",
                hint=_NOT_FOUND_HINTS.get(
                    source, "Pass an existing directory to --fleet, or unset BAY_FLEET."
                ),
            )
        # Every Ansible command of this run now works on this fleet, whatever
        # the working directory is. See bay_cli/ansible.py.
        from bay_cli import ansible

        ansible.bind_fleet(fleet_root)
        return cls(fleet_root=fleet_root, framework_root=package_root(), source=source)


NO_FLEET_MESSAGE = "no fleet selected"
NO_FLEET_HINT = (
    "Pick one of these ways: pass --fleet <path> before the command, "
    f"set {FLEET_ENV}=<path>, or set {FLEET_NAME_ENV}=<name> "
    "(a fleet in ~/.config/bay/fleets; `bay fleet ls` lists them). "
    "Inside an app repo, the fleet named in bay.toml is used. "
    "Inside a fleet folder, or in a folder with one fleet next to it, that fleet is used. "
    "To register a checkout you have, run `bay fleet link <path>`. "
    "No fleet yet? Run `bay fleet init <name>`."
)

_NOT_FOUND_HINTS = {
    SOURCE_FLEET_HERE: "The folder went away while Bay looked at it. Run the command again.",
    SOURCE_FLEET_ABOVE: "The folder went away while Bay looked at it. Run the command again.",
}


def _fleet_named_by_bay_toml(start: Path) -> str | None:
    """The ``fleet`` of the nearest bay.toml at or above ``start``, or None."""
    found = _bay_toml_with_a_fleet(start)
    return found[1] if found is not None else None


def _bay_toml_with_a_fleet(start: Path) -> tuple[Path, str] | None:
    """``(bay.toml, its fleet)`` for the nearest bay.toml at or above ``start``, or None.

    A bay.toml that cannot be read, or has no ``fleet`` string, is skipped
    here: ``bay toml validate`` is the place that reports a broken file.
    """
    import tomllib

    for directory in [start, *start.parents]:
        candidate = directory / "bay.toml"
        if not candidate.is_file():
            continue
        try:
            doc = tomllib.loads(candidate.read_text())
        except (OSError, tomllib.TOMLDecodeError):
            return None
        name = doc.get("fleet")
        return (candidate, name) if isinstance(name, str) and name else None
    return None


def fleet_dir_above(start: Path) -> Path | None:
    """Step 5a: the nearest directory at or above ``start`` that holds ``bay.fleet.toml``."""
    for directory in [start, *start.parents]:
        if (directory / _FLEET_MARKER).is_file():
            return directory
    return None


def _never_searched(start: Path) -> set[Path]:
    """Directories step 5b never looks into: home, its parents, the root, the fleets folder."""
    skip = {Path(start.anchor), fleets_root().resolve()}
    try:
        home = Path.home().resolve()
    except (RuntimeError, OSError):
        return skip
    return skip | {home, *home.parents}


def _fleets_inside(folder: Path) -> list[Path]:
    """The direct children of ``folder`` that are fleets, once per real path, sorted by name.

    A symlink to a fleet counts. A name that starts with ``.`` does not. A folder
    that cannot be listed holds none.
    """
    try:
        children = sorted(folder.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    found: dict[Path, Path] = {}
    for child in children:
        if child.name.startswith("."):
            continue
        try:
            if child.is_dir() and (child / _FLEET_MARKER).is_file():
                found.setdefault(child.resolve(), child)
        except OSError:
            continue
    return list(found.values())


def fleet_in_folder_above(start: Path) -> Path | None:
    """Step 5b: the one fleet that lives in ``start`` or in a parent of it.

    Nearest folder first. A folder with more than one fleet raises
    :class:`BayError`: Bay does not guess.
    """
    skip = _never_searched(start)
    for folder in [start, *start.parents]:
        if folder.resolve() in skip:
            continue
        fleets = _fleets_inside(folder)
        if len(fleets) == 1:
            return fleets[0]
        if len(fleets) > 1:
            names = ", ".join(str(f) for f in fleets)
            raise FleetSelectionError(
                f"more than one fleet lives in {folder}: {names}",
                reason=REASON_FLEET_AMBIGUOUS,
                candidates=[str(f) for f in fleets],
                hint="Pass --fleet <path> before the command, or cd into one of them.",
            )
    return None


def _fleet_from_fleets_dir() -> Path | None:
    """Discovery step 4: ``~/.config/bay/fleets/<name>``, only if ``BAY_FLEET_NAME`` is set."""
    name = os.environ.get(FLEET_NAME_ENV)
    if not name:
        return None
    return fleet_dir_for_name(
        name,
        origin=FLEET_NAME_ENV,
        hint=(
            f"Unset {FLEET_NAME_ENV}, clone the fleet there "
            f"(`bay fleet init {name} --from <url>`), "
            "or link a checkout that exists (`bay fleet link <path>`)."
        ),
    )


def fleets_root() -> Path:
    """``$XDG_CONFIG_HOME/bay/fleets`` (default ``~/.config/bay/fleets``)."""
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "bay" / "fleets"
    return Path.home() / _FLEETS_DIR


def fleet_dir_for_name(name: str, *, hint: str | None = None, origin: str | None = None) -> Path:
    """``~/.config/bay/fleets/<name>``. Raises BayError when it is not a directory.

    ``name`` must be a fleet name, not a path: an absolute path or ``../`` would
    select any folder, and Bay runs code from the folder it selects. ``origin``
    says where the name comes from, for that error.
    """
    if not _FLEET_NAME_RE.fullmatch(name):
        raise FleetSelectionError(
            f"{name!r} is not a fleet name" + (f" (from {origin})" if origin else ""),
            reason=REASON_FLEET_NAME,
            hint="Use lowercase letters, digits and hyphens, and start with a letter or digit. "
            "To use a fleet folder by its path, pass --fleet <path>.",
        )
    candidate = fleets_root() / name
    if not candidate.is_dir():
        raise BayError(
            f"fleet '{name}' not found at {candidate}",
            hint=hint
            or (
                f"Clone it there (`bay fleet init {name} --from <url>`), "
                "link a checkout that exists (`bay fleet link <path>`), "
                "or pass --fleet <path>."
            ),
        )
    return candidate


@dataclass
class GlobalOptions:
    """What the root Typer callback stores in ``typer.Context.obj``.

    ``Context`` is resolved lazily: commands such as ``bay secret`` must keep
    working outside any fleet, so the lookup waits until a command asks.
    """

    fleet: Path | None = None
    _resolved: Context | None = field(default=None, repr=False)

    def context(self) -> Context:
        if self._resolved is None:
            self._resolved = Context.resolve(self.fleet)
        return self._resolved


def context_from(ctx: typer.Context | None) -> Context:
    """Return the :class:`Context` for a running command.

    ``ctx.obj`` is the root callback's :class:`GlobalOptions`, or an already
    built :class:`Context` (tests and programmatic callers). With no context
    at all, discovery runs with no ``--fleet`` flag.
    """
    obj = ctx.find_root().obj if ctx is not None else None
    if isinstance(obj, Context):
        return obj
    if isinstance(obj, GlobalOptions):
        return obj.context()
    return Context.resolve(None)


def _fleet_is_explicit(ctx: typer.Context | None) -> bool:
    obj = ctx.find_root().obj if ctx is not None else None
    if isinstance(obj, Context):
        # SOURCE_FLEET_HERE and SOURCE_FLEET_ABOVE are found, not named: not explicit.
        return obj.source in (SOURCE_FLAG, SOURCE_ENV, SOURCE_BAY_TOML, SOURCE_FLEETS_DIR)
    if isinstance(obj, GlobalOptions) and obj.fleet is not None:
        return True
    return bool(
        os.environ.get(FLEET_ENV)
        or os.environ.get(FLEET_NAME_ENV)
        or _fleet_named_by_bay_toml(Path.cwd())
    )


def context_or_cwd(ctx: typer.Context | None) -> Context:
    """Like :func:`context_from`, but a project-less directory means "here".

    For the commands that edit fleet files by hand-run verbs and work before any
    fleet is set up (``bay server add`` in a fresh directory). A fleet the operator
    named on purpose (``--fleet``, ``BAY_FLEET``, ``BAY_FLEET_NAME``, or the
    ``fleet`` of a bay.toml) is never replaced by the working directory: that
    error is raised. A fleet you stand in (step 5a) wins. A fleet that only lives
    in or above the folder you stand in (step 5b) does not: a fresh folder next to a fleet is
    where a new fleet starts, so the result stays the working directory.
    """
    try:
        cx = context_from(ctx)
    except BayError:
        if _fleet_is_explicit(ctx):
            raise
        return Context.for_fleet_root(Path.cwd(), source=SOURCE_CWD)
    if cx.source != SOURCE_FLEET_ABOVE:
        return cx
    from bay_cli import ansible

    ansible.bind_fleet(None)
    here = Context.for_fleet_root(Path.cwd(), source=SOURCE_CWD)
    obj = ctx.find_root().obj if ctx is not None else None
    if isinstance(obj, GlobalOptions):
        obj._resolved = here
    return here
