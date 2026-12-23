"""Server modes, the fleet boundary, and the argument checks every tool uses.

The boundary is what keeps an agent from choosing where credentials go. A fleet file
names the ``bayd`` endpoints that receive ``BAYD_TOKEN`` and the hosts that SSH agent
forwarding reaches, so a tool takes a registered fleet *name* and never a path.
"""
from __future__ import annotations

import contextlib
import os
import re
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal, get_args

from bay_cli.context import FLEET_NAME_ENV, fleets_root
from bay_cli.errors import BayError
from bay_cli.mcp.protocol import (
    FLEET_OUT_OF_BOUNDS,
    NO_FLEET,
    VALIDATION_ERROR,
    McpToolError,
)

#: What the server may do. Each mode includes the ones before it.
McpMode = Literal["knowledge", "read-only", "deploy"]
MCP_MODES: Final[tuple[McpMode, ...]] = get_args(McpMode)
DEFAULT_MODE: Final[McpMode] = "read-only"

SAFE_IDENT_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
#: Wider than an identifier: tag lists, image references, branch names.
_CLI_ARG_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._,:@+=/-]*$")
_MAX_ARG_CHARS: Final = 512

_FLEET_FILE: Final = "bay.fleet.toml"

RUNTIME_SECRET_ENV: Final = (
    "BAYD_TOKEN",
    "BAYD_BEARER_TOKEN",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "RESTIC_PASSWORD",
    "AWS_SECRET_ACCESS_KEY",
    "OPENROUTER_API_KEY",
)
#: A shorter value would redact ordinary words.
MIN_RUNTIME_SECRET_CHARS: Final = 8


def mode_allows(mode: McpMode, min_mode: McpMode) -> bool:
    """True when a server in ``mode`` may offer something that needs ``min_mode``."""
    return MCP_MODES.index(mode) >= MCP_MODES.index(min_mode)


def _shown(value: object) -> str:
    text = repr(value)
    return text if len(text) <= 80 else text[:77] + "..."


def _checked(value: object, label: str, pattern: re.Pattern[str], allowed: str) -> str:
    # fullmatch, because `$` alone also accepts a trailing newline.
    if isinstance(value, str) and len(value) <= _MAX_ARG_CHARS and pattern.fullmatch(value):
        return value
    raise McpToolError(
        VALIDATION_ERROR,
        f"invalid {label}: {_shown(value)}",
        hint=f"{label} must start with a letter or digit and may contain only {allowed}.",
        data={"field": label},
    )


def validate_safe_ident(value: object, label: str) -> str:
    """A name (fleet, env, project, service, box). Rejects paths, ``..`` and flags."""
    return _checked(value, label, SAFE_IDENT_RE, "letters, digits, '.', '_' and '-'")


def validate_cli_arg(value: object, label: str) -> str:
    """A value for a child ``bay`` command. Rejects flags, shell syntax and ``..`` segments.

    Callers still pass it as ``--option=value``, or after ``--`` for a positional.
    """
    checked = _checked(value, label, _CLI_ARG_RE, "letters, digits and . _ , : @ + = / -")
    if ".." in checked.split("/"):
        raise McpToolError(
            VALIDATION_ERROR,
            f"invalid {label}: {_shown(value)}",
            hint=f"{label} must not contain a '..' path segment.",
            data={"field": label},
        )
    return checked


def _is_fleet(path: Path) -> bool:
    try:
        return (path / _FLEET_FILE).is_file()
    except OSError:
        return False


def registered_fleets() -> dict[str, Path]:
    """Every fleet in ``~/.config/bay/fleets``: name to real path, sorted by name."""
    try:
        entries = sorted(fleets_root().iterdir(), key=lambda p: p.name)
    except OSError:
        return {}
    return {
        entry.name: entry.resolve()
        for entry in entries
        if SAFE_IDENT_RE.fullmatch(entry.name) and _is_fleet(entry)
    }


@dataclass(frozen=True)
class StartupFleet:
    path: Path
    name: str | None


def fleet_display_name(fleet_dir: Path) -> str | None:
    """``name`` of the fleet file, else the folder name; None when neither is a safe name.

    The name goes into the ``initialize`` instructions, so free text is not allowed.
    """
    try:
        declared = tomllib.loads((fleet_dir / _FLEET_FILE).read_text(encoding="utf-8")).get("name")
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        declared = None
    for candidate in (declared, fleet_dir.name):
        if isinstance(candidate, str) and SAFE_IDENT_RE.fullmatch(candidate):
            return candidate
    return None


def resolve_startup_fleet(value: str | Path) -> StartupFleet:
    """The fleet the *operator* pinned: a registered name, or a folder path.

    A registered name wins over a folder with that name in the working directory, because
    a client starts the server in the repository it works on, and that one can be
    untrusted. ``./name`` means the folder.

    Only for ``--fleet`` and ``BAY_FLEET``. Tool arguments go through
    :meth:`McpConfig.resolve_fleet`, which accepts no paths.
    """
    # The pattern has no separator and no leading dot or tilde, so a path never fits.
    is_name = SAFE_IDENT_RE.fullmatch(str(value)) is not None
    path = registered_fleets().get(str(value)) if is_name else None
    if path is None:
        path = Path(value).expanduser().resolve()
        if not _is_fleet(path):
            raise BayError(
                f"not a fleet: {value} (no {_FLEET_FILE} there, and no registered fleet "
                "has that name)",
                hint="Pass a fleet folder or a name that `bay fleet ls` lists.",
            )
    # Never on stdout: that is the protocol. (Without a stderr, `print` would go there.)
    if sys.stderr is not None:
        with contextlib.suppress(OSError, ValueError):
            print(f"bay mcp: using the fleet at {path}", file=sys.stderr)
    return StartupFleet(path=path, name=fleet_display_name(path))


@dataclass(frozen=True)
class McpConfig:
    """What the operator chose when the server started. Nothing changes it later."""

    mode: McpMode = DEFAULT_MODE
    startup_fleet_dir: Path | None = None
    startup_fleet_name: str | None = None
    log_file: Path | None = None
    extra_secrets: frozenset[str] = field(default_factory=frozenset, repr=False)

    def __post_init__(self) -> None:
        if self.mode not in MCP_MODES:
            raise ValueError(f"unknown mode {self.mode!r}, expected one of {MCP_MODES}")

    def resolve_fleet(self, fleet_name: str | None) -> Path:
        """The fleet folder for a tool's ``fleet`` argument.

        A pinned server serves its own fleet only. An unpinned one serves the
        registered fleets, by name. With no name it takes ``BAY_FLEET_NAME``, or the
        only registered fleet, and otherwise asks.
        """
        name = None if fleet_name is None else validate_safe_ident(fleet_name, "fleet")
        if self.startup_fleet_dir is not None:
            if name is None or name == self.startup_fleet_name:
                return self.startup_fleet_dir
            raise McpToolError(
                FLEET_OUT_OF_BOUNDS,
                f"this server is locked to the fleet {self.startup_fleet_name!r}",
                hint="Omit `fleet`, or ask the operator to start `bay mcp` for the other fleet.",
                data={"fleet": name},
            )

        fleets = registered_fleets()
        if name is not None:
            if name in fleets:
                return fleets[name]
            raise McpToolError(
                FLEET_OUT_OF_BOUNDS,
                f"no registered fleet is named {name!r}",
                hint="Use a name from `registered`. The operator adds one with "
                "`bay fleet link <path>`.",
                data={"fleet": name, "registered": list(fleets)},
            )

        default = os.environ.get(FLEET_NAME_ENV, "")
        if default in fleets:
            return fleets[default]
        if not default and len(fleets) == 1:
            return next(iter(fleets.values()))
        raise McpToolError(
            NO_FLEET,
            f"{FLEET_NAME_ENV} names no registered fleet" if default else "no fleet selected",
            hint="Pass `fleet` with a name from `registered`."
            if fleets
            else "The operator registers one with `bay fleet link <path>` or "
            "`bay fleet init <name>`, or starts `bay mcp --fleet <path>`.",
            data={"registered": list(fleets)},
        )


def capture_runtime_env_secrets(environ: Mapping[str, str] | None = None) -> frozenset[str]:
    """Secret values of this process, so the scrubber can redact them literally."""
    source = os.environ if environ is None else environ
    values = (source.get(name, "").strip() for name in RUNTIME_SECRET_ENV)
    return frozenset(value for value in values if len(value) >= MIN_RUNTIME_SECRET_CHARS)
