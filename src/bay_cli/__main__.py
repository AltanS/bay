"""``python -m bay_cli <verb>``: the same entry point as the installed ``bay`` script.

``bay mcp`` runs its child commands this way, so they use the interpreter and the
checkout of the server itself and not whatever ``bay`` is first on ``PATH``.

Pass ``-P`` when the working directory is a fleet: without it Python looks for modules
there first, so a stray ``typer.py`` in the fleet would run as code.
"""

from __future__ import annotations

from bay_cli.cli import _main

if __name__ == "__main__":
    _main()
