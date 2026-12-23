"""``python3 -m bay_reconcile.swap <spec-json> --image <image-ref>`` — single-container swap CLI.

Used by webhook rebuilds and single-service deployments to swap one container
to a new image using the exact same fail-closed canary / rename-to-rollback
recreate machinery as full ``bay_reconcile`` passes.

The spec JSON uses the same schema as one entry of a reconcile bundle
(:func:`bay_reconcile.bundle.spec_from_dict`), except secrets stay out of the
JSON: ``env`` may be empty/omitted alongside ``env_file: "<path>"`` on disk,
which this CLI parses at runtime.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .bundle import spec_from_dict
from .docker_client import DockerClient
from .executor import _apply
from .models import CanarySwap, ContainerSpec, ReconcilerConfig, Recreate
from .observe import HASH_LABEL, MANAGED_LABEL, parse_port_specs
from .planner import canary_allowed


def parse_env_file(content: str) -> dict[str, str]:
    """Parse ``KEY=VALUE`` env file content into a dict.

    Mirrors ``bay_filters.parse_env_file``: ignores blank lines and ``#``
    comments, splits on the first ``=``, and unescapes ``$$`` -> ``$``
    (``env.j2`` double-escapes ``$`` for Docker Compose).
    """
    env: dict[str, str] = {}
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        env[key] = value.replace("$$", "$")
    return env


def _load_spec(
    raw: Mapping[str, Any],
    *,
    image: str,
    client: DockerClient,
) -> ContainerSpec:
    """Resolve a single-container spec JSON dict for swapping to ``image``."""
    data: dict[str, Any] = dict(raw)
    data["image"] = image
    data.setdefault("type", "service")

    env: dict[str, str] = {}
    env_file = data.get("env_file")
    if isinstance(env_file, str) and env_file:
        env_path = Path(env_file)
        if not env_path.is_file():
            # The spec names a file only for a container that has env. Without
            # it the app would start with no secret. Nothing is stopped yet.
            raise FileNotFoundError(f"the env file of {data.get('name')!r} is missing: {env_path}")
        env.update(parse_env_file(env_path.read_text(encoding="utf-8")))
    raw_env = data.get("env")
    if isinstance(raw_env, Mapping):
        env.update({str(k): str(v) for k, v in raw_env.items()})
    data["env"] = env

    config_hash = str(data.get("config_hash") or "").strip()
    if not config_hash:
        raw_labels = data.get("labels")
        if isinstance(raw_labels, Mapping):
            config_hash = str(raw_labels.get(HASH_LABEL) or "").strip()
    if not config_hash and data.get("name"):
        existing = client.inspect(str(data["name"]))
        if existing.exists and existing.config_hash:
            config_hash = existing.config_hash
    data["config_hash"] = config_hash

    return spec_from_dict(data)


def _choose_action(spec: ContainerSpec) -> CanarySwap | Recreate:
    """Use CanarySwap when zero-downtime is safe, otherwise Recreate."""
    if canary_allowed(spec):
        return CanarySwap(spec, "swap")
    return Recreate(spec, "swap")


def swap_container(
    raw_spec: Mapping[str, Any],
    *,
    image: str,
    client: DockerClient,
    config: ReconcilerConfig,
) -> str:
    """Load ``raw_spec`` with ``image`` override and apply a single-container swap."""
    spec = _load_spec(raw_spec, image=image, client=client)
    parse_port_specs(spec.ports)  # a port that does not parse must fail before the stop
    action = _choose_action(spec)
    return _apply(action, client, config)


def _positive_float(name: str, value: float) -> float:
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a positive number, got {value!r}")
    return value


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m bay_reconcile.swap")
    parser.add_argument("spec_json", help="path to a single container spec JSON file")
    parser.add_argument("--image", required=True, help="image reference to deploy")
    parser.add_argument("--canary-timeout", type=float, default=None)
    parser.add_argument("--stop-timeout", type=float, default=None)
    parser.add_argument("--release-timeout", type=float, default=None)
    parser.add_argument(
        "--skip-release",
        action="store_true",
        help="do not run the release command (a rollback to the previous image)",
    )
    parser.add_argument("--log-flush-unit", default=None)
    parser.add_argument("--log-flush-timeout", type=float, default=None)
    parser.add_argument("--log-flush-systemctl", default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))

    try:
        raw = json.loads(Path(args.spec_json).read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise ValueError("spec JSON must be an object")

        defaults = ReconcilerConfig()
        healthcheck_timeout = (
            _positive_float("--canary-timeout", args.canary_timeout)
            if args.canary_timeout is not None
            else defaults.healthcheck_timeout
        )
        stop_timeout = (
            max(1, int(round(_positive_float("--stop-timeout", args.stop_timeout))))
            if args.stop_timeout is not None
            else defaults.stop_timeout
        )
        release_timeout = (
            _positive_float("--release-timeout", args.release_timeout)
            if args.release_timeout is not None
            else defaults.release_timeout
        )
        log_flush_timeout = (
            _positive_float("--log-flush-timeout", args.log_flush_timeout)
            if args.log_flush_timeout is not None
            else defaults.log_flush_timeout
        )
        log_flush_unit = args.log_flush_unit or defaults.log_flush_unit
        log_flush = (
            frozenset({str(raw["name"])})
            if args.log_flush_unit and raw.get("name")
            else frozenset()
        )
        log_flush_systemctl = args.log_flush_systemctl or defaults.log_flush_systemctl

        cfg = ReconcilerConfig(
            healthcheck_timeout=healthcheck_timeout,
            stop_timeout=stop_timeout,
            release_timeout=release_timeout,
            run_release=not args.skip_release,
            log_flush=log_flush,
            log_flush_unit=log_flush_unit,
            log_flush_timeout=log_flush_timeout,
            log_flush_systemctl=log_flush_systemctl,
        )
    except (OSError, ValueError) as exc:
        print(f"swap failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    # Local import: the docker SDK is only needed at run time, on the host.
    from .sdk_client import SdkDockerClient

    client = SdkDockerClient(
        managed_label=str(raw.get("managed_label") or MANAGED_LABEL),
        stack=str(raw.get("stack") or "bay"),
    )
    try:
        status = swap_container(raw, image=args.image, client=client, config=cfg)
    except Exception as exc:  # noqa: BLE001 - report failure cleanly and exit 1
        print(f"swap failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print(status)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
