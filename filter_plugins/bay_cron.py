"""The ``bay_on_calendar`` filter: a five-field cron line as a systemd ``OnCalendar``.

The conversion itself is ``to_on_calendar`` of src/bay_cli/cron.py, the one that
``bay compile`` uses for ``[[jobs]]``. The backup timer had its own copy in Jinja,
which read only plain numbers: ``0 */6 * * *`` became one run a day at 00:00.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

_CRON_MODULE_PATH = Path(__file__).resolve().parent.parent / "src" / "bay_cli" / "cron.py"
_UTC_SUFFIX = " UTC"
_cron_module: ModuleType | None = None


def _cron() -> ModuleType:
    """src/bay_cli/cron.py, loaded by path on first use (bay_cli is not installed for Ansible)."""
    global _cron_module
    if _cron_module is None:
        spec = importlib.util.spec_from_file_location("bay_cron_lines", _CRON_MODULE_PATH)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _cron_module = module
    return _cron_module


def bay_on_calendar(schedule: Any, utc: Any = False, target: Any = "") -> str:
    """``"0 */6 * * *"`` -> ``"*-*-* 00/6:00:00"``, with `` UTC`` only when ``utc`` is true.

    ``to_on_calendar`` always ends in `` UTC``. A schedule from bay.toml is UTC, but a
    fleet resource schedule and ``backup_schedule`` are box time, and that must not move.
    ``utc`` can be a string, because Ansible may hand a templated var over as text.

    Raises ValueError, with ``target`` in the text, for a line that a timer cannot express.
    """
    try:
        calendar = _cron().to_on_calendar(str(schedule))
    except ValueError as exc:
        owner = f" of {str(target)!r}" if target else ""
        raise ValueError(
            f"the schedule {str(schedule)!r}{owner} cannot become a systemd timer: {exc}"
        ) from exc
    if str(utc).strip().lower() in ("true", "yes", "on", "1"):
        return calendar
    return calendar.removesuffix(_UTC_SUFFIX)


class FilterModule:
    """Ansible entry point."""

    def filters(self) -> dict[str, Any]:
        return {"bay_on_calendar": bay_on_calendar}
