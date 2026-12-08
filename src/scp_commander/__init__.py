"""SCP Commander: a two-panel TUI file manager over scp."""

from __future__ import annotations

import argparse
import os
import shutil
import sys

from .app import DEFAULT_LARGE_BYTES, MB, SCPCommander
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
    p.add_argument(
        "--large-mb",
        type=int,
        default=DEFAULT_LARGE_BYTES // MB,
        help="ask for confirmation before copying more than this many MB (default: %(default)s)",
    )
    args = p.parse_args(argv)

    for tool in ("ssh", "scp"):
        if not shutil.which(tool):
            p.error(f"'{tool}' was not found on PATH; it is required.")
    host, _, rpath = args.remote.partition(":")
    if not host or host.startswith("-"):
        p.error("remote must look like [user@]host[:path]")
    local_dir = os.path.abspath(os.path.expanduser(args.local))
    if not os.path.isdir(local_dir):
        p.error(f"local directory does not exist: {local_dir}")
    if args.port is not None and not 0 < args.port < 65536:
        p.error("port must be between 1 and 65535")
    if args.identity and not os.path.isfile(os.path.expanduser(args.identity)):
        p.error(f"identity file not found: {args.identity}")
    if args.large_mb < 0:
        p.error("--large-mb must be >= 0")

    remote = RemoteBackend(
        host,
        port=args.port,
        identity=os.path.expanduser(args.identity) if args.identity else None,
    )
    app = SCPCommander(
        LocalBackend(),
        remote,
        local_path=local_dir,
        remote_path=rpath,
        large_bytes=args.large_mb * MB,
    )
    try:
        app.run()
    except KeyboardInterrupt:
        sys.exit(130)
