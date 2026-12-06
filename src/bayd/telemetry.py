"""Prometheus exposition metrics and dead-man's-switch heartbeat registry."""
from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from bay_reconcile.models import ContainerState

_DURATION_BUCKETS: tuple[float, ...] = (
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
    60.0,
)


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _fmt_labels(labels: Mapping[str, str]) -> str:
    if not labels:
        return ""
    pairs = [f'{k}="{_escape_label(v)}"' for k, v in sorted(labels.items())]
    return "{" + ",".join(pairs) + "}"


class TelemetryRegistry:
    """Thread-safe metrics registry exporting Prometheus text and heartbeat payloads."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._started_at = time.time()
        self._deploys_total: dict[str, int] = {"ok": 0, "failed": 0}
        self._duration_buckets: dict[float, int] = {b: 0 for b in _DURATION_BUCKETS}
        self._duration_count: int = 0
        self._duration_sum: float = 0.0
        self._last_reconcile_duration: float = 0.0
        self._last_reconcile_ts: float = 0.0
        self._last_reconcile_ok: bool | None = None
        self._container_health: dict[str, tuple[int, int, int]] = {}
        # container -> (running: 0/1, healthy: 0/1, restarts)
        self._backup_timestamps: dict[str, float] = {}
        self._forensic_bundles_total: int = 0
        self._builds_total: dict[tuple[str, str], int] = {}

    def record_reconcile(
        self,
        *,
        ok: bool,
        duration_seconds: float,
        changed: bool = False,
    ) -> None:
        del changed  # reserved for future label breakdown
        dur = max(0.0, float(duration_seconds))
        with self._lock:
            key = "ok" if ok else "failed"
            self._deploys_total[key] = self._deploys_total.get(key, 0) + 1
            self._duration_count += 1
            self._duration_sum += dur
            self._last_reconcile_duration = dur
            self._last_reconcile_ts = time.time()
            self._last_reconcile_ok = ok
            for bound in _DURATION_BUCKETS:
                if dur <= bound:
                    self._duration_buckets[bound] += 1

    def update_container_states(self, states: Mapping[str, ContainerState]) -> None:
        with self._lock:
            updated: dict[str, tuple[int, int, int]] = {}
            for name, state in states.items():
                if not state.exists:
                    continue
                running = 1 if state.running else 0
                healthy = 1 if (state.running and state.health in (None, "healthy")) else 0
                updated[name] = (running, healthy, int(state.restart_count))
            self._container_health = updated

    def record_backup(self, target: str, *, timestamp: float | None = None) -> None:
        with self._lock:
            self._backup_timestamps[target] = (
                float(timestamp) if timestamp is not None else time.time()
            )

    def record_forensic(self, count: int = 1) -> None:
        with self._lock:
            self._forensic_bundles_total += max(0, int(count))

    def record_build(self, service: str, result: str) -> None:
        with self._lock:
            key = (service, result)
            self._builds_total[key] = self._builds_total.get(key, 0) + 1

    def render_prometheus(self) -> str:
        """Render all tracked metrics in valid Prometheus text exposition format."""
        lines: list[str] = []
        with self._lock:
            lines.append("# HELP bayd_deploys_total Total reconciler apply passes by outcome.")
            lines.append("# TYPE bayd_deploys_total counter")
            for outcome in ("ok", "failed"):
                lines.append(
                    f'bayd_deploys_total{{result="{outcome}"}} '
                    f"{self._deploys_total.get(outcome, 0)}"
                )

            lines.append(
                "# HELP bayd_reconcile_duration_seconds Reconcile duration histogram."
            )
            lines.append("# TYPE bayd_reconcile_duration_seconds histogram")
            for bound in _DURATION_BUCKETS:
                lines.append(
                    f'bayd_reconcile_duration_seconds_bucket{{le="{bound:g}"}} '
                    f"{self._duration_buckets[bound]}"
                )
            lines.append(
                f'bayd_reconcile_duration_seconds_bucket{{le="+Inf"}} {self._duration_count}'
            )
            lines.append(f"bayd_reconcile_duration_seconds_sum {self._duration_sum:.6f}")
            lines.append(f"bayd_reconcile_duration_seconds_count {self._duration_count}")

            lines.append(
                "# HELP bayd_reconcile_last_duration_seconds Duration of most recent reconcile."
            )
            lines.append("# TYPE bayd_reconcile_last_duration_seconds gauge")
            lines.append(
                f"bayd_reconcile_last_duration_seconds {self._last_reconcile_duration:.6f}"
            )

            lines.append("# HELP bayd_container_running Whether a managed container is running.")
            lines.append("# TYPE bayd_container_running gauge")
            for cname, (running, _, _) in sorted(self._container_health.items()):
                lines.append(f"bayd_container_running{_fmt_labels({'container': cname})} {running}")

            lines.append("# HELP bayd_container_healthy Whether a managed container is healthy.")
            lines.append("# TYPE bayd_container_healthy gauge")
            for cname, (_, healthy, _) in sorted(self._container_health.items()):
                lines.append(f"bayd_container_healthy{_fmt_labels({'container': cname})} {healthy}")

            lines.append(
                "# HELP bayd_container_restarts Container restart count from Docker inspect."
            )
            lines.append("# TYPE bayd_container_restarts gauge")
            for cname, (_, _, restarts) in sorted(self._container_health.items()):
                lines.append(
                    f"bayd_container_restarts{_fmt_labels({'container': cname})} {restarts}"
                )

            lines.append(
                "# HELP bayd_backup_last_success_timestamp_seconds "
                "Unix timestamp of last successful backup."
            )
            lines.append("# TYPE bayd_backup_last_success_timestamp_seconds gauge")
            for target, ts in sorted(self._backup_timestamps.items()):
                lines.append(
                    "bayd_backup_last_success_timestamp_seconds"
                    f"{_fmt_labels({'target': target})} {ts:.3f}"
                )

            lines.append(
                "# HELP bayd_forensic_bundles_total Total forensic bundles captured on failure."
            )
            lines.append("# TYPE bayd_forensic_bundles_total counter")
            lines.append(f"bayd_forensic_bundles_total {self._forensic_bundles_total}")

            if self._builds_total:
                lines.append("# HELP bayd_builds_total Total on-host webhook/pull builds.")
                lines.append("# TYPE bayd_builds_total counter")
                for (svc, res), count in sorted(self._builds_total.items()):
                    lines.append(
                        f"bayd_builds_total{_fmt_labels({'service': svc, 'result': res})} {count}"
                    )

        return "\n".join(lines) + "\n"

    def dead_mans_switch_payload(
        self,
        *,
        box_name: str,
        env: str,
        bayd_version: str = "3.0.0",
    ) -> dict[str, Any]:
        """Build a structured heartbeat payload for external dead-man's-switch monitors."""
        now = time.time()
        with self._lock:
            total = len(self._container_health)
            healthy = sum(1 for _, h, _ in self._container_health.values() if h == 1)
            unhealthy = total - healthy
            backup_ages = {
                target: max(0.0, round(now - ts, 3))
                for target, ts in sorted(self._backup_timestamps.items())
            }
            return {
                "box": box_name,
                "env": env,
                "bayd_version": bayd_version,
                "timestamp": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "uptime_seconds": round(max(0.0, now - self._started_at), 3),
                "containers": {
                    "total": total,
                    "healthy": healthy,
                    "unhealthy": unhealthy,
                },
                "last_reconcile_ok": self._last_reconcile_ok,
                "last_reconcile_timestamp": self._last_reconcile_ts or None,
                "forensic_bundles_total": self._forensic_bundles_total,
                "backup_age_seconds": backup_ages,
            }
