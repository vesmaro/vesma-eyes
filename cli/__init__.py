"""vesma-eyes board CLI (`python3 -m cli`, card cli-board-utility).

Subcommands:
- ``serve``                     — run the board server (unit profile)
- ``account reset-password``    — set a new password for an account
- ``account create``            — create an account (owner|member)
- ``account list``              — list accounts (no hash material)

Stdlib-only contract: this package must import cleanly under the ubuntu
distrobox's SYSTEM python3 (the systemd unit runs ``python3 -m cli serve``
without the repo venv). ``server.security`` (itself stdlib-only) is
imported lazily inside cli.account.mint_hash, and ``uvicorn`` lazily
inside cli.serve.run — so ``account`` legs never require uvicorn/fastapi.
"""
from __future__ import annotations

import sys
from pathlib import Path

# Resolve the repo root from this file's location (NOT from cwd): the
# wrapper script and `python3 -m cli` may be invoked from any directory,
# and `server.*` must resolve to THIS tree regardless.
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
