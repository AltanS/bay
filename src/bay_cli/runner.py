"""Subprocess runner with Rich spinner integration."""

import subprocess
import sys
from contextlib import contextmanager, nullcontext
from pathlib import Path

from rich.markup import escape

from bay_cli.console import SPINNER, console
from bay_cli.console.output import is_json_mode
from bay_cli.errors import BayError


@contextmanager
def _spinner(message: str):
    """Wrap a block with a Rich spinner, printing result on exit."""
    with console.status(f"  {escape(message)}", spinner="dots", spinner_style=SPINNER):
        yield
    # Status context manager clears the spinner on exit —
    # success/failure mark is printed by the caller after yield returns.


def _show_child_output(text: str) -> None:
    """Print what a child process wrote: as text, never as Rich markup.

    In JSON mode it goes to stderr, because stdout holds one JSON document.
    """
    if is_json_mode():
        print(text, file=sys.stderr)
    else:
        console.print(text, markup=False, highlight=False, emoji=False)


def run(
    cmd: list[str],
    *,
    message: str = "",
    capture: bool = True,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
    input: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute a command with optional spinner and output capture.

    Args:
        cmd: Command and arguments.
        message: Spinner message. Empty string means no spinner.
        capture: If True, capture stdout/stderr and only show on failure.
                 If False, stream output live to terminal (all of it to
                 stderr in JSON mode).
        cwd: Working directory.
        env: Additional environment variables (merged with os.environ).
        check: Raise BayError on non-zero exit code.
        input: Text for the child's stdin. Use it for a secret: ``cmd`` is
               readable in ``/proc`` and is part of the error message.
    """
    import os

    full_env = {**os.environ, **(env or {})}
    # Only named when set, so a child without input keeps the terminal's stdin.
    stdin = {} if input is None else {"input": input}

    # ── Stream mode (capture=False): forward to terminal directly ────
    if not capture:
        result = subprocess.run(
            cmd,
            stdout=sys.stderr if is_json_mode() else sys.stdout,
            stderr=sys.stderr,
            text=True,
            cwd=cwd,
            env=full_env,
            **stdin,
        )
        if result.returncode != 0 and check:
            raise BayError(f"Command failed with exit code {result.returncode}")
        return result

    # ── Capture mode: run with optional spinner ──────────────────────
    use_spinner = bool(message) and not is_json_mode()
    ctx = _spinner(message) if use_spinner else nullcontext()

    with ctx:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            cwd=cwd,
            env=full_env,
            **stdin,
        )

    # ── Report result ────────────────────────────────────────────────
    if use_spinner:
        if result.returncode == 0:
            console.print(f"  [green]\u2713[/green] {escape(message)}")
        else:
            console.print(f"  [red]\u2717[/red] {escape(message)}")

    if result.returncode != 0:
        output = (result.stdout or "") + (result.stderr or "")
        if output.strip():
            if use_spinner:
                console.print()
            _show_child_output(output.rstrip())
            if use_spinner:
                console.print()
        if check:
            raise BayError(f"Command failed: {' '.join(cmd)}")

    return result
