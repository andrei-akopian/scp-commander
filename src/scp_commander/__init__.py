"""Command line entry point."""

from __future__ import annotations

import argparse
import os

from .app import SCPCommander
from .backends import LocalBackend, RemoteBackend


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        prog="scp-commander",
        description="Two-panel TUI file manager over scp: local on the left, remote on the right.",
    )
    p.add_argument("remote", help="remote location: [user@]host[:path]")
    p.add_argument("-l", "--local", default=os.getcwd(), help="starting local directory (default: cwd)")
    p.add_argument("-p", "--port", type=int, help="ssh port")
    p.add_argument("-i", "--identity", help="ssh identity file")
    args = p.parse_args(argv)

    host, _, rpath = args.remote.partition(":")
    if not host:
        p.error("remote must look like [user@]host[:path]")
    remote = RemoteBackend(host, port=args.port, identity=args.identity)
    local = LocalBackend()
    app = SCPCommander(local, remote, local_path=args.local)
    app.start_paths["right"] = rpath
    app.run()
