"""Receipt locking tests (``bay_reconcile.receipt._receipt_lock``).

Verifies that concurrent ``stamp_main`` and ``write_receipt`` operations on the
same env serialize via ``fcntl.flock`` on ``<receipt_dir>/.<env>.lock`` and
never lose stamps or corrupt the receipt JSON.
"""
from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from bay_reconcile import receipt


def _sample_receipt(names: list[str]) -> dict[str, Any]:
    return {
        "receipt_version": receipt.RECEIPT_VERSION,
        "env": "production",
        "box": "app-1",
        "deployed_at": "2026-10-06T10:00:00Z",
        "framework_version": "2.0.0",
        "framework_commit": None,
        "fleet_commit": None,
        "fleet_dirty": False,
        "result": "ok",
        "containers": [
            {
                "name": name,
                "image": f"acme/{name}:latest",
                "image_ref": f"acme/{name}:latest",
                "commit": None,
                "commit_source": None,
                "commit_tags": None,
                "config_hash": f"h-{name}",
                "action": "noop",
                "failed": False,
                "healthy": True,
            }
            for name in names
        ],
        "projects": {},
    }


def test_receipt_lock_creates_env_lockfile_and_serializes(tmp_path: Path) -> None:
    path = receipt.receipt_path("production", tmp_path)
    lock_file = tmp_path / ".production.lock"
    order: list[str] = []
    acquired = threading.Event()

    def holder() -> None:
        with receipt._receipt_lock(path):
            order.append("t1-enter")
            acquired.set()
            time.sleep(0.15)
            order.append("t1-exit")

    def waiter() -> None:
        acquired.wait(timeout=5)
        with receipt._receipt_lock(path):
            order.append("t2-enter")
            order.append("t2-exit")

    t1 = threading.Thread(target=holder)
    t2 = threading.Thread(target=waiter)
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert lock_file.exists()
    assert order == ["t1-enter", "t1-exit", "t2-enter", "t2-exit"]


def test_concurrent_stamps_never_lose_updates(tmp_path: Path) -> None:
    names = [f"svc-{i}" for i in range(12)]
    path = receipt.receipt_path("production", tmp_path)
    receipt.write_receipt(_sample_receipt(names), path)

    barrier = threading.Barrier(len(names))

    def stamp_one(idx: int) -> int:
        name = names[idx]
        commit = f"{idx:012x}"
        barrier.wait(timeout=5)
        return receipt.stamp_main(
            [
                "--env",
                "production",
                "--name",
                name,
                "--commit",
                commit,
                "--image",
                f"acme/{name}:{commit}",
                "--dir",
                str(tmp_path),
            ]
        )

    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        codes = list(pool.map(stamp_one, range(len(names))))

    assert all(code == 0 for code in codes)
    final = json.loads(path.read_text(encoding="utf-8"))
    by_name = {c["name"]: c for c in final["containers"]}
    for idx, name in enumerate(names):
        expected_commit = f"{idx:012x}"
        assert by_name[name]["commit"] == expected_commit
        assert by_name[name]["image"] == f"acme/{name}:{expected_commit}"


def test_concurrent_write_receipt_and_stamp_stay_valid_json(tmp_path: Path) -> None:
    names = ["web", "api"]
    path = receipt.receipt_path("production", tmp_path)
    receipt.write_receipt(_sample_receipt(names), path)

    errors: list[Exception] = []

    def writer() -> None:
        try:
            for i in range(15):
                doc = _sample_receipt(names)
                doc["deployed_at"] = f"2026-10-06T10:00:{i:02d}Z"
                receipt.write_receipt(doc, path)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def stamper() -> None:
        try:
            for i in range(15):
                commit = f"a{i:011x}"
                code = receipt.stamp_main(
                    [
                        "--env",
                        "production",
                        "--name",
                        "web",
                        "--commit",
                        commit,
                        "--image",
                        f"acme/web:{commit}",
                        "--dir",
                        str(tmp_path),
                    ]
                )
                assert code == 0
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=writer)
    t2 = threading.Thread(target=stamper)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert errors == []
    parsed = json.loads(path.read_text(encoding="utf-8"))
    assert parsed["env"] == "production"
    assert len(parsed["containers"]) == 2
