"""`bay plan --remote` must not fail on a box that gets its first log archive.

The plan runs the deploy in check mode. There the `group` task only predicts
the reader group, so the group does not exist yet, and the `user` task that
adds the app user to it failed with "Group <reader group> does not exist".
Every first rollout of `logs` on a box was blocked at plan time (seen live on
eu2, 2026-12-02).

This runs the two real tasks from the role with ansible-playbook --check on
localhost, for the current user and a group that does not exist. Check mode
needs no root and changes nothing.
"""

from __future__ import annotations

import getpass
import os
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parent.parent
_TASKS = _REPO_ROOT / "roles" / "log_archive" / "tasks" / "main.yml"

_GROUP_TASK = "Create log_archive reader group"
_USER_TASK = "Add app_user to log_archive reader group"


def _group_tasks() -> list[dict]:
    doc = yaml.safe_load(_TASKS.read_text())
    block = next(t for t in doc if t.get("name") == "Provision log archival")["block"]
    tasks = [t for t in block if t.get("name") in (_GROUP_TASK, _USER_TASK)]
    assert [t["name"] for t in tasks] == [_GROUP_TASK, _USER_TASK]
    return tasks


@pytest.mark.skipif(shutil.which("ansible-playbook") is None, reason="needs ansible-playbook")
def test_check_mode_passes_when_the_reader_group_is_new(tmp_path):
    group = f"bay-test-no-such-group-{uuid.uuid4().hex[:8]}"
    play = [
        {
            "hosts": "localhost",
            "connection": "local",
            "gather_facts": False,
            "vars": {"app_user": getpass.getuser(), "log_archive_group": group},
            "tasks": _group_tasks(),
        }
    ]
    playbook = tmp_path / "play.yml"
    playbook.write_text(yaml.safe_dump(play, sort_keys=False))
    env = {**os.environ, "ANSIBLE_NOCOLOR": "1", "ANSIBLE_LOCALHOST_WARNING": "False"}
    run = subprocess.run(
        ["ansible-playbook", "--check", "-i", "localhost,", str(playbook)],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    out = run.stdout + run.stderr
    assert run.returncode == 0, out
    assert "does not exist" not in out
    assert "failed=0" in out


def test_user_task_still_runs_outside_check_mode():
    user_task = _group_tasks()[1]
    when = user_task.get("when", "")
    assert "ansible_check_mode" in when
    assert "is changed" in when
