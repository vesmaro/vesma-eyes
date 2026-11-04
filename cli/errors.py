"""Typed CLI errors.

Every handled failure surfaces through main() as exit code 1 with a
single ``vesma-eyes: error: ...`` line on stderr. Messages are
owner-facing: state what happened and what to do — and never carry
secret material (passwords, hashes, token values).
"""
from __future__ import annotations


class CliError(Exception):
    """Base class for handled CLI failures (main() exits 1)."""


class EnvFileError(CliError):
    """The env file is missing, unreadable, or not parseable under
    set-a-compatible semantics."""


class DataDirError(CliError):
    """The board data dir / board.db is missing or not a board database."""


class AccountInputError(CliError):
    """Account field rejected at the CLI boundary (username shape, role)."""


class PasswordPolicyError(CliError):
    """Password rejected by policy (length 8..512, mismatch, roundtrip
    self-check) — nothing is ever written."""


class AccountNotFound(CliError):
    """No account row for the requested username."""


class AccountExists(CliError):
    """Username already registered (UNIQUE COLLATE NOCASE) — nothing written."""


class ServiceControlError(CliError):
    """A systemctl --user interaction failed."""
