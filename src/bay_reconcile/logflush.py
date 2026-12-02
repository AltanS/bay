"""Run the host log archiver once, with a limit that holds.

The reconciler runs as the app user. The archiver needs root, so it is started
through its systemd unit: ``sudo -n systemctl start --no-block <unit>``. The
limit has to be real, and two obvious ways to get it are not:

* ``subprocess.run(["sudo", ..., "start", unit], timeout=30)`` waits on a root
  child. When the time is up Python sends SIGKILL, and a process that runs as
  root answers EPERM, so the call does not end. The same holds for
  ``timeout 30 sudo ...`` in a shell.
* The unit's own ``TimeoutStartSec=30`` starts counting when the unit starts.
  A start job that waits behind ``docker.service`` has not started yet, so the
  timer does not run.

So the start call asks for the job and returns (``--no-block``), and this module
polls the unit state, which a plain user can read. All waiting happens in this
process, against one deadline. A child that does not return is abandoned, never
waited for.

The unit is done when its state is ``inactive`` or ``failed`` and the time it
last went inactive (``InactiveEnterTimestampMonotonic``) is newer than before
the request. A run that is already going when the flush begins started before
the lines we want, so it is waited out first and a second run is requested.
"""
from __future__ import annotations

import subprocess
import tempfile
import time
from collections.abc import Callable

#: Set by tests.
SUDO = "sudo"
SYSTEMCTL = "/usr/bin/systemctl"

#: Seconds the ``sudo ... start --no-block`` call itself may take. It only
#: queues a job, so a longer call means something is wrong.
START_CALL_LIMIT = 5.0
#: Seconds one ``systemctl show`` may take.
SHOW_LIMIT = 5.0
POLL_SECONDS = 0.25
#: States of a run that is going (it started, or is stopping, before our lines).
_BUSY = ("activating", "deactivating")


class FlushError(RuntimeError):
    """The archiver did not finish within the limit, or could not be started."""


def _show(unit: str, left: float, systemctl: str) -> tuple[str, str]:
    try:
        done = subprocess.run(
            [systemctl, "show", unit, "-p", "ActiveState", "-p", "InactiveEnterTimestampMonotonic"],
            capture_output=True,
            text=True,
            timeout=max(0.5, min(SHOW_LIMIT, left)),
            check=False,
        )
    except subprocess.TimeoutExpired as err:
        raise FlushError("systemctl show did not answer") from err
    state = mark = ""
    for line in done.stdout.splitlines():
        key, _, value = line.partition("=")
        if key == "ActiveState":
            state = value.strip()
        elif key == "InactiveEnterTimestampMonotonic":
            mark = value.strip()
    return state, mark


def _request_start(unit: str, left: float, systemctl: str) -> None:
    """Queue one run of ``unit``. Abandons the call when it does not return."""
    with tempfile.TemporaryFile() as err_file:
        proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            [SUDO, "-n", systemctl, "start", "--no-block", unit],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=err_file,
            start_new_session=True,
        )
        try:
            code = proc.wait(timeout=max(0.5, min(START_CALL_LIMIT, left)))
        except subprocess.TimeoutExpired as err:
            try:
                proc.kill()
            except OSError:
                pass  # a root child cannot be killed by this user: leave it
            raise FlushError("the start call did not return") from err
        if code != 0:
            err_file.seek(0)
            lines = err_file.read().decode(errors="replace").strip().splitlines()
            raise FlushError(f"exit {code}: {lines[-1] if lines else 'no output'}")


def flush_unit(
    unit: str,
    *,
    limit: float = 30.0,
    systemctl: str | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Run ``unit`` once and wait for it to end, for at most ``limit`` seconds.

    Raises :class:`FlushError` on a failure or when the limit passes; the caller
    treats both as non-fatal. ``systemctl`` is the path the sudoers rule names
    (``log_archive_systemctl_path``); it defaults to ``SYSTEMCTL``.
    """
    ctl = systemctl or SYSTEMCTL
    deadline = clock() + limit

    def left() -> float:
        return deadline - clock()

    state, _ = _show(unit, left(), ctl)
    while state in _BUSY:
        if left() <= 0:
            raise FlushError(f"a run was still going after {limit:g}s")
        sleep(POLL_SECONDS)
        state, _ = _show(unit, left(), ctl)
    _, before = _show(unit, left(), ctl)
    _request_start(unit, left(), ctl)
    while True:
        state, mark = _show(unit, left(), ctl)
        if state in ("inactive", "failed") and mark != before:
            if state == "failed":
                raise FlushError("the archiver unit failed")
            return
        if left() <= 0:
            raise FlushError(
                f"the archiver did not finish within {limit:g}s (state {state or '?'})"
            )
        sleep(POLL_SECONDS)
