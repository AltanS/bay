"""What this server can do here: its mode, the fleets, the app repo, and its own code.

Everything is a read. Of files that hold a secret it only says whether they exist, and git
runs without ``fetch`` and without its optional index refresh, so a look never gets in the
way of a ``bay up``.
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import threading
import time
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from bay_cli.context import fleets_root, package_root
from bay_cli.errors import BayError
from bay_cli.mcp.config import (
    SAFE_IDENT_RE,
    McpConfig,
    fleet_display_name,
    mode_allows,
    registered_fleets,
)
from bay_cli.mcp.protocol import McpToolError, server_version

PROJECT_DIR_ENV: Final = "CLAUDE_PROJECT_DIR"
PROBE_TIMEOUT_SECONDS: Final = 2.0
#: For all boxes together. A name lookup has no timeout of its own.
_PROBE_DEADLINE_SECONDS: Final = 5.0
_GIT_TIMEOUT_SECONDS: Final = 5.0
_MAX_TOML_BYTES: Final = 1024 * 1024
_FLEET_FILE: Final = "bay.fleet.toml"


# ── small readers ───────────────────────────────────────────────────────────


def _git(repo: Path, *args: str) -> str | None:
    """The output of a git read, or None when it failed."""
    try:
        done = subprocess.run(
            ["git", "-C", str(repo), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_GIT_TIMEOUT_SECONDS,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def read_toml(path: Path) -> dict[str, Any] | None:
    """A small TOML file, or None when it cannot be read."""
    try:
        if path.stat().st_size > _MAX_TOML_BYTES:
            return None
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None


def _read_json_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _safe_name(value: object) -> str | None:
    """A name from a file, when it is one. Free text must not reach the model as a name."""
    return value if isinstance(value, str) and SAFE_IDENT_RE.fullmatch(value) else None


def box_table(doc: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """``[boxes.<name>]`` of a fleet file."""
    boxes = (doc or {}).get("boxes")
    if not isinstance(boxes, Mapping):
        return {}
    return {str(name): dict(cfg) for name, cfg in boxes.items() if isinstance(cfg, Mapping)}


def box_envs(doc: Mapping[str, Any] | None) -> list[str]:
    """The box envs of a fleet file, sorted."""
    return sorted({str(cfg["env"]) for cfg in box_table(doc).values() if cfg.get("env")})


# ── is this server older than its code? ─────────────────────────────────────


@dataclass(frozen=True)
class SourceStamp:
    """Identifies the code of a checkout: its commit, and size and time of each source file."""

    head: str | None
    files: str


def source_stamp(root: Path) -> SourceStamp:
    digest = hashlib.sha256()
    for path in sorted((root / "src").rglob("*.py")):
        try:
            info = path.stat()
        except OSError:
            continue
        digest.update(f"{path}\0{info.st_size}\0{info.st_mtime_ns}\n".encode())
    return SourceStamp(head=_git(root, "rev-parse", "HEAD"), files=digest.hexdigest())


_startup_stamp: SourceStamp | None = None
_startup_lock = threading.Lock()


def record_startup() -> None:
    """Remember the code this process started with. Only the first call counts."""
    global _startup_stamp
    with _startup_lock:
        if _startup_stamp is None:
            _startup_stamp = source_stamp(package_root())


def server_stale() -> bool:
    """True when the checkout changed after the start, so this process runs old code."""
    record_startup()
    return source_stamp(package_root()) != _startup_stamp


# ── the app repo ────────────────────────────────────────────────────────────


def project_dirs() -> list[Path]:
    """Where the user works: ``CLAUDE_PROJECT_DIR`` when it is a folder, then the cwd."""
    found: list[Path] = []
    named = os.environ.get(PROJECT_DIR_ENV, "")
    if os.path.isabs(named) and os.path.isdir(named):
        found.append(Path(named))
    try:
        found.append(Path.cwd())
    except OSError:  # the folder was deleted
        pass
    return found


def nearest_bay_toml(start: Path) -> Path | None:
    """The first ``bay.toml`` in ``start`` or a folder above it."""
    for folder in (start, *start.parents):
        candidate = folder / "bay.toml"
        if candidate.is_file():
            return candidate
    return None


def find_app_toml() -> Path | None:
    """The ``bay.toml`` of the app repo that the user works in."""
    return next(filter(None, map(nearest_bay_toml, project_dirs())), None)


def _app_repo(config: McpConfig) -> dict[str, Any]:
    path = find_app_toml()
    if path is None:
        return {"found": False}
    doc = read_toml(path)
    declared = _safe_name((doc or {}).get("fleet"))
    # A pinned server says nothing about which other fleets this machine has.
    selectable = (
        {config.startup_fleet_name}
        if config.startup_fleet_dir is not None
        else set(registered_fleets())
    )
    info: dict[str, Any] = {
        "found": True,
        "project_name": _safe_name((doc or {}).get("name")),
        "declared_fleet": declared,
        "declared_fleet_registered": declared is not None and declared in selectable,
        "bay_toml_path": str(path),
    }
    if doc is None:
        info["problem"] = 'the file is not readable TOML; see bay_check(kind="toml")'
    return info


# ── the fleet ───────────────────────────────────────────────────────────────


def fleet_label(config: McpConfig, fleet_dir: Path) -> str | None:
    """The name a tool takes for ``fleet_dir``."""
    if fleet_dir == config.startup_fleet_dir:
        return config.startup_fleet_name
    names = (name for name, path in registered_fleets().items() if path == fleet_dir)
    return next(names, None) or fleet_display_name(fleet_dir)


def _fleet_list(config: McpConfig, active: str | None) -> list[dict[str, Any]]:
    if config.startup_fleet_dir is not None:
        return [{"name": config.startup_fleet_name, "has_fleet_file": True, "active": True}]
    try:
        entries = sorted(fleets_root().iterdir(), key=lambda path: path.name)
    except OSError:
        return []
    return [
        {
            "name": entry.name,
            "has_fleet_file": (entry / _FLEET_FILE).is_file(),
            "active": entry.name == active,
        }
        for entry in entries
        if SAFE_IDENT_RE.fullmatch(entry.name) and entry.is_dir()
    ]


def _git_info(fleet_dir: Path) -> dict[str, Any]:
    """Branch, commit and sync state as of the last fetch. Bay's own records do not count."""
    from bay_cli.fleetsync import DIRTY_EXCLUDE

    exclude = [f":(exclude){name}" for name in DIRTY_EXCLUDE]
    status = _git(fleet_dir, "status", "--porcelain=v2", "--branch", "--", ".", *exclude)
    if status is None:
        return {"is_git": False}
    lines = status.splitlines()
    heads = dict(line[2:].split(" ", 1) for line in lines if line.startswith("# "))
    changed = sum(1 for line in lines if not line.startswith("#"))
    info: dict[str, Any] = {
        "is_git": True,
        "branch": heads.get("branch.head"),
        "head": heads.get("branch.oid"),
        "dirty": changed > 0,
        "changed_files": changed,
        "upstream": heads.get("branch.upstream"),
        "as_of": "last fetch",
    }
    counts = heads.get("branch.ab", "").split()
    if len(counts) == 2:
        ahead, behind = abs(int(counts[0])), abs(int(counts[1]))
        info.update(ahead=ahead, behind=behind, in_sync=ahead == behind == 0)
    return info


def _lock_info(fleet_dir: Path) -> dict[str, Any] | None:
    """The run that holds the fleet right now, or None."""
    from bay_cli import fleetsync

    try:
        holder = fleetsync.lock_holder(fleet_dir)
    except (BayError, OSError) as exc:
        return {"problem": str(exc)}
    if holder is None:
        return None
    known = {key: holder.get(key) for key in ("verb", "env", "pid", "host", "started_at")}
    return {"message": fleetsync.busy_message(holder), **known}


def _has_entries(folder: Path) -> bool:
    try:
        return any(not entry.name.startswith(".") for entry in folder.iterdir())
    except OSError:
        return False


def _has_local_signer(fleet_dir: Path) -> bool:
    """Whether a signing key of this machine is there. The files are not opened."""
    keys = fleet_dir / ".bay-keys"
    host = socket.gethostname()
    signers = (keys / "signers" / f"{name}.ed25519.key" for name in {host, host.split(".")[0]})
    return any(
        path.is_file() for path in (*signers, keys / "signing.ed25519.key", keys / "signing.key")
    )


def _bayd_boxes(fleet_dir: Path, doc: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """The boxes that say they run ``bayd``, with the endpoint a migration recorded."""
    from bay_cli.v3_control import target_boxes_for_env

    state = box_table(_read_json_object(fleet_dir / "bay.v3.state.json"))
    return {
        name: cfg
        for env in box_envs(doc)
        for name, cfg in target_boxes_for_env(doc, env, fleet_dir=fleet_dir).items()
        if cfg.get("bayd_url")
        or cfg.get("transport") == "bayd"
        or state.get(name, {}).get("engine") == "bayd"
    }


def _fleet_info(fleet_dir: Path, name: str | None) -> dict[str, Any]:
    from bay_cli import compat
    from bay_cli.fleet import fleet_format

    doc = read_toml(fleet_dir / _FLEET_FILE)
    state = box_table(_read_json_object(fleet_dir / "bay.v3.state.json"))
    root = package_root()
    info: dict[str, Any] = {
        "name": name,
        "format": None if doc is None else fleet_format(doc),
        "primary_env": (doc or {}).get("primary_env", "production"),
        "boxes": [
            {
                "name": box,
                "env": cfg.get("env"),
                "v3_state": state.get(box, {}).get("engine", "ansible"),
            }
            for box, cfg in sorted(box_table(doc).items())
        ],
        "bay_compat": compat.check(fleet_dir, compat.installed_version(root)).to_dict(),
        "ansible_vendor_ready": _has_entries(root / "vendor" / "roles")
        and _has_entries(root / "vendor" / "collections"),
        "vault_pass_present": (fleet_dir / ".vault_pass").is_file(),
        "v3_keys_present": (fleet_dir / "bay.v3.keys.json").is_file(),
        "v3_local_signer_present": _has_local_signer(fleet_dir),
        "bayd_token_env_set": any(
            os.environ.get(var) for var in ("BAYD_TOKEN", "BAYD_BEARER_TOKEN")
        ),
        "lock_holder": _lock_info(fleet_dir),
        "git": _git_info(fleet_dir),
    }
    if doc is None:
        info["problem"] = f'{_FLEET_FILE} is not readable TOML; see bay_check(kind="fleet")'
    return info


# ── the probe ───────────────────────────────────────────────────────────────


def probe_boxes(fleet_dir: Path) -> list[dict[str, Any]]:
    """Ask ``/v1/health`` of every box with ``bayd``, all at once. Never raises.

    That endpoint needs no login, so the probe does not send the ``bayd`` token.
    """
    from bay_cli.v3_client import BaydClient
    from bay_cli.v3_control import default_box_client

    try:
        boxes = _bayd_boxes(fleet_dir, read_toml(fleet_dir / _FLEET_FILE) or {})
    except BayError:
        return []
    answers: dict[str, dict[str, Any]] = {}

    def ask(name: str, cfg: Mapping[str, Any]) -> None:
        try:
            client = default_box_client(name, {**cfg, "transport": "bayd"})
            assert isinstance(client, BaydClient)
            client.bearer_token = None
            client.timeout = PROBE_TIMEOUT_SECONDS
            health = client.health()
            answers[name] = {"reachable": bool(health.get("ok")), "version": health.get("version")}
        except Exception as exc:  # noqa: BLE001 - one bad box must not fail the call
            answers[name] = {"reachable": False, "error": str(exc)}

    threads = [threading.Thread(target=ask, args=item, daemon=True) for item in boxes.items()]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + _PROBE_DEADLINE_SECONDS
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))
    late = {"reachable": False, "error": "no answer in time"}
    return [
        {"box": name, "env": cfg.get("env"), **answers.get(name, late)}
        for name, cfg in sorted(boxes.items())
    ]


# ── all of it ───────────────────────────────────────────────────────────────


def collect_context(
    config: McpConfig, *, fleet: str | None = None, probe: bool = False
) -> dict[str, Any]:
    """The payload of ``bay_context``. Raises only for a ``fleet`` that may not be used."""
    fleet_dir: Path | None = None
    fleet_problem: McpToolError | None = None
    try:
        fleet_dir = config.resolve_fleet(fleet)
    except McpToolError as exc:
        if fleet is not None:
            raise
        fleet_problem = exc

    name = None if fleet_dir is None else fleet_label(config, fleet_dir)
    fleets = _fleet_list(config, name)
    app_repo = _app_repo(config)
    info = None if fleet_dir is None else _fleet_info(fleet_dir, name)
    may_ask_boxes = mode_allows(config.mode, "read-only")
    stale = server_stale()

    actions: list[str] = []
    if stale:
        actions.append("The Bay checkout changed. The operator restarts this MCP server.")
    if fleet_problem is not None:
        if not fleets and not app_repo["found"]:
            actions += [
                "The operator creates a fleet with `bay fleet init <name>`.",
                "Then `bay init` in the app repo drafts a bay.toml and registers the app.",
            ]
        elif fleet_problem.hint:
            actions.append(fleet_problem.hint)
    if info is not None and not info["ansible_vendor_ready"]:
        actions.append("Ansible roles are missing. The operator runs `bay self update`.")

    context: dict[str, Any] = {
        "ok": True,
        "bay_version": server_version(),
        "mode": config.mode,
        "default_plane": "pinned",
        "capabilities": {
            "knowledge": True,
            "local_fleet": info is not None,
            "live_boxes": may_ask_boxes and info is not None and bool(info["boxes"]),
            "deploy_enabled": config.mode == "deploy" and info is not None,
        },
        "server_stale": stale,
        "fleet_pinned": config.startup_fleet_dir is not None,
        "fleets": fleets,
        "fleet": info,
        "app_repo": app_repo,
        "next_actions": actions,
    }
    if probe:
        if fleet_dir is None:
            context["probe"] = {"skipped": "no fleet selected"}
        elif not may_ask_boxes:
            context["probe"] = {"skipped": "knowledge mode contacts no box"}
        else:
            context["probe"] = {"boxes": probe_boxes(fleet_dir)}
    return context
