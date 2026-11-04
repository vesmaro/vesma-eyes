"""``cli serve``: unit-profile launcher for the board server.

Loads the env file into ``os.environ`` FIRST (``server.app`` reads
VESMARO_* configuration at import time), then runs uvicorn
programmatically — same process, same import string the unit used before
(``server.app:app``), minus the subprocess indirection.
"""
from __future__ import annotations

import argparse
from pathlib import Path

from .envfile import load_env_file

# Defaults pinned to the unit profile (board.env in the distrobox home);
# each one is overridable by flag (CR-039: subcommand = WHAT, flag = HOW).
DEFAULT_ENV_FILE = Path(
    "/var/home/abyss/.distrobox/ubuntu/home/.config/vesma-board/board.env")
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8140


def add_serve_parser(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = sub.add_parser("serve", help="run the vesma-eyes board server")
    parser.add_argument(
        "--env-file", type=Path, default=DEFAULT_ENV_FILE,
        help=f"env file sourced into the process (default: {DEFAULT_ENV_FILE})")
    parser.add_argument(
        "--host", default=DEFAULT_HOST,
        help=f"bind host (default: {DEFAULT_HOST})")
    parser.add_argument(
        "--port", type=int, default=DEFAULT_PORT,
        help=f"bind port (default: {DEFAULT_PORT})")
    return parser


def run(args: argparse.Namespace) -> None:
    """Load env, then serve. Blocks until uvicorn shuts down."""
    pairs = load_env_file(args.env_file)
    # One structured startup line (observability): file and bind ONLY.
    # Env VALUES may carry tokens and are never printed.
    print(f"vesma-eyes serve: env_file={args.env_file} "
          f"({len(pairs)} variables) host={args.host} port={args.port}",
          flush=True)
    import uvicorn  # lazy: the account legs must not require uvicorn

    uvicorn.run("server.app:app", host=args.host, port=args.port)
