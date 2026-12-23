"""CLI entrypoint: ``python3 -m bayd [--config /etc/bay/bayd.toml] [--listen 127.0.0.1:9443]``."""
from __future__ import annotations

import argparse
import signal
import sys
import threading
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from .config import BaydConfig, load_config
from .reconciler import BAYD_VERSION
from .server import create_server


def _parse_listen(listen: str) -> tuple[str, int]:
    if ":" not in listen:
        raise ValueError(f"--listen must be HOST:PORT, got {listen!r}")
    host, _, port_str = listen.rpartition(":")
    host = host.strip("[]") or "127.0.0.1"
    port = int(port_str)
    if port < 0 or port > 65535:
        raise ValueError(f"invalid listen port: {port}")
    return host, port


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m bayd",
        description="Bay v3 host reconciliation daemon",
    )
    parser.add_argument(
        "--config",
        default="/etc/bay/bayd.toml",
        help="Path to bayd TOML or JSON config file",
    )
    parser.add_argument(
        "--listen",
        default=None,
        help="Override listen address (HOST:PORT, e.g. 127.0.0.1:9443)",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="Print bayd version and exit",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))

    if args.version:
        print(f"bayd {BAYD_VERSION}")
        return 0

    cfg_path = Path(args.config)
    if cfg_path.is_file():
        config = load_config(cfg_path)
    else:
        config = BaydConfig()

    if args.listen:
        host, port = _parse_listen(args.listen)
        config = replace(config, listen_host=host, listen_port=port)

    # Local import so unit tests never require the docker SDK unless running the real daemon.
    from bay_reconcile.sdk_client import SdkDockerClient

    docker_client = SdkDockerClient(
        managed_label=config.managed_label,
        stack=config.stack,
    )
    server = create_server(config, docker_client=docker_client)

    def _stop_serving() -> None:
        server.begin_drain()
        server.shutdown()

    def _shutdown_handler(signum: int, _frame: object) -> None:
        del signum
        # server.shutdown() blocks until serve_forever() exits, so calling it
        # synchronously from the main-thread signal handler deadlocks.
        threading.Thread(target=_stop_serving, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown_handler)
    signal.signal(signal.SIGINT, _shutdown_handler)

    bound_host, bound_port = server.server_address[0], server.server_address[1]
    host_text = (
        bound_host.decode("utf-8", errors="replace")
        if isinstance(bound_host, bytes | bytearray)
        else str(bound_host)
    )
    print(f"bayd {BAYD_VERSION} listening on {host_text}:{bound_port}", file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    if not server.drain(config.shutdown_grace_seconds):
        print(
            f"bayd: stopped while a change was still running after "
            f"{config.shutdown_grace_seconds:g}s; check the containers and the receipt",
            file=sys.stderr,
            flush=True,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
