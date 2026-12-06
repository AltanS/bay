"""Role-local re-export shim for top-level ``filter_plugins/bay_filters.py``.

Ansible loads role-local ``filter_plugins/`` alongside playbook-level
``filter_plugins/``. Rather than keeping a duplicated copy that drifts, this
module loads the canonical top-level ``filter_plugins/bay_filters.py`` and
re-exports its symbols and ``FilterModule`` for the container_lifecycle role.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

_TOP_PATH = Path(__file__).resolve().parents[3] / "filter_plugins" / "bay_filters.py"
_spec = importlib.util.spec_from_file_location("_bay_filters_canonical", _TOP_PATH)
assert _spec is not None and _spec.loader is not None
_top = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_top)

for _name in dir(_top):
    if not _name.startswith("__"):
        globals()[_name] = getattr(_top, _name)


class FilterModule:
    """Container-lifecycle role filter plugin delegating to canonical bay_filters."""

    def filters(self):
        all_filters = _top.FilterModule().filters()
        return {
            name: all_filters[name]
            for name in (
                "parse_env_file",
                "to_docker_networks",
                "bay_traefik_labels",
                "bay_traefik_global_labels",
                "bay_watchtower_labels",
                "bay_healthcheck",
                "bay_prefix_volumes",
                "bay_log_rotation_spec",
            )
        }
