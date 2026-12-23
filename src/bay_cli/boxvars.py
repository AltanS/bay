"""Read plain variables from the fleet's group_vars, in the order Ansible reads them.

The compile is pure (fleet file + bay.toml files), but a few bay.toml keys are
only safe on a box configured a certain way, and that configuration lives in
group_vars. ``bay plan`` reads a few more (``backup_enabled``, ``build_server``,
``stack_name``). This is the one reader for all of them.

Between groups: ``<box group>``, then ``<box env>``, then ``all``; the first group
that sets the key wins. Within a group, as Ansible does it:

* ``group_vars/<group>/`` when that folder exists, and then never the flat
  ``group_vars/<group>.yml``; else ``<group>.yml``, else ``<group>.yaml``.
* The files of a folder in name order, and the last file that sets the key wins.

A vault file is skipped, and a Jinja value is not evaluated: a flag that is not
a literal fails closed. Not read, though Ansible does: a file with no suffix, a
``.json`` file and a folder inside the group folder.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

import yaml

_TRUE = ("true", "yes", "on", "1")
_FALSE = ("false", "no", "off", "0")


def group_files(root: Path, group: str) -> list[Path]:
    """The plain YAML files Ansible reads for ``group``, in its order (a later one wins)."""
    base = root / "group_vars"
    folder = base / group
    if folder.is_dir():
        # An empty folder hides the flat file too.
        found = [*folder.glob("*.yml"), *folder.glob("*.yaml")]
        return sorted(f for f in found if f.is_file() and not f.name.startswith("."))
    for flat in (base / f"{group}.yml", base / f"{group}.yaml"):
        if flat.is_file():
            return [flat]
    return []


def group_var(
    root: Path, groups: Iterable[str], key: str, *, skip: Callable[[Path], bool] | None = None
) -> tuple[bool, Any, Path | None]:
    """``(found, value, file)`` of ``key`` in the first of ``groups`` that sets it.

    ``skip`` leaves out files by path (a caller that never opens a secrets file).
    A vault file and a file that is not valid YAML count as not there.
    """
    for group in groups:
        for path in reversed(group_files(root, group)):
            if skip is not None and skip(path):
                continue
            try:
                text = path.read_text()
            except (OSError, UnicodeDecodeError):
                continue
            if text.lstrip().startswith("$ANSIBLE_VAULT"):
                continue
            try:
                data = yaml.safe_load(text)
            except yaml.YAMLError:
                continue
            if isinstance(data, Mapping) and key in data:
                return True, data[key], path
    return False, None, None


def _groups(box_name: str, box: Mapping[str, Any]) -> list[str]:
    out: list[str] = []
    for group in (box.get("group"), box.get("env"), "all"):
        if isinstance(group, str) and group and group not in out:
            out.append(group)
    if not box.get("group") and box_name not in out:
        out.insert(0, box_name)
    return out


def box_var(root: Path, box_name: str, box: Mapping[str, Any], key: str) -> tuple[bool, Any, str]:
    """``(found, value, source)``; ``source`` names the file, or the folders searched."""
    groups = _groups(box_name, box)
    found, value, path = group_var(root, groups, key)
    if found and path is not None:
        return True, value, str(path.relative_to(root))
    searched = ", ".join(f"group_vars/{g}" for g in groups)
    return False, None, searched


def box_flag(root: Path, box_name: str, box: Mapping[str, Any], key: str) -> tuple[Any, str]:
    """``(state, source)``: state is True, False, None (unset) or the raw value
    when it is neither a boolean nor a boolean word (a Jinja expression)."""
    found, value, source = box_var(root, box_name, box, key)
    if not found:
        return None, source
    if isinstance(value, bool):
        return value, source
    if isinstance(value, str):
        word = value.strip().lower()
        if word in _TRUE:
            return True, source
        if word in _FALSE:
            return False, source
    return repr(value), source
