"""Account administration legs of the CLI (reset-password / create / list).

Discipline (mirrors the server's ME-080 contour):
- password material exists only in locals; hashing goes through
  ``server.security.hash_password`` — the same scrypt envelope the server
  verifies — with a verify ROUNDTRIP before anything touches the DB;
- the database is ``$VESMARO_DATA/board.db`` (unit default below);
  parameterized SQL only; usernames are NOCASE-unique; timestamps use the
  store's ``_now()`` format;
- rows returned to the CLI output layer carry username/role/timestamps —
  never hash material;
- nothing is written unless every validation and the hash roundtrip
  passed first.
"""
from __future__ import annotations

import re
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from .errors import (
    AccountExists,
    AccountInputError,
    AccountNotFound,
    DataDirError,
    PasswordPolicyError,
    ServiceControlError,
)

# The unit profile's value of VESMARO_DATA (board.env). The CLI default
# keeps `vesma-eyes account ...` working without sourcing the env file;
# VESMARO_DATA (when set and non-empty) always wins.
DEFAULT_DATA_DIR = Path("/var/home/abyss/.local/share/vesmaro-board-migrated")
DB_FILENAME = "board.db"

BOARD_SERVICE = "vesmaro-board.service"

# Register-body parity with server.app (AccountRegisterIn): stored
# lowercase, 3..32 chars, [a-z0-9_-], must start with alnum. Passwords
# 8..512 per NIST SP 800-63B — length only, no composition rules.
_USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{2,31}$")
_PASSWORD_MIN = 8
_PASSWORD_MAX = 512
ROLES = ("owner", "member")


def resolve_db_path(environ: dict[str, str] | None = None) -> Path:
    """``$VESMARO_DATA/board.db``, falling back to the unit's data dir."""
    import os

    env = os.environ if environ is None else environ
    data_dir = Path(env.get("VESMARO_DATA") or DEFAULT_DATA_DIR)
    return data_dir / DB_FILENAME


def _now() -> str:
    """Timestamp format parity with server.store._now()."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _connect(db_path: Path) -> sqlite3.Connection:
    """Open the board DB read-write; honest failure when it is not one.

    The existence check comes BEFORE sqlite3.connect — connect() would
    silently create an empty database at a wrong path otherwise.
    """
    if not db_path.is_file():
        raise DataDirError(
            f"board database not found: {db_path} "
            "(point VESMARO_DATA at the board data dir)")
    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    try:
        has_accounts = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='accounts'"
        ).fetchone()
    except sqlite3.DatabaseError as exc:
        db.close()
        raise DataDirError(f"not a readable board database ({db_path}): {exc}") from exc
    if has_accounts is None:
        db.close()
        raise DataDirError(f"no accounts table in {db_path}: not a board data dir")
    return db


def mint_hash(password: str) -> str:
    """Hash via the server's scrypt envelope and self-check the result.

    Raises (before ANY database write) if the freshly minted hash fails
    its own verify roundtrip — the recover-account precedent.
    """
    from server.security import hash_password, verify_password

    encoded = hash_password(password)
    if not verify_password(password, encoded):
        raise PasswordPolicyError(
            "password hash failed its verify roundtrip; nothing written")
    return encoded


def _validate_password(password: str) -> None:
    if not _PASSWORD_MIN <= len(password) <= _PASSWORD_MAX:
        raise PasswordPolicyError(
            f"password must be {_PASSWORD_MIN}..{_PASSWORD_MAX} characters "
            "(NIST SP 800-63B, length-only); nothing written")


def reset_password(db_path: Path, username: str, password: str) -> str:
    """Set a new password for an EXISTING account; return its canonical name.

    Idempotent: re-running with the same password converges (UPDATE, not
    INSERT). ``last_login_at`` is deliberately untouched — it means "last
    login", not "last password change". Nothing is written when the
    password is rejected or the account does not exist.
    """
    name = username.strip().lower()
    if not 1 <= len(name) <= 32:
        raise AccountInputError(
            f"invalid username {username!r}: expected 1..32 characters")
    _validate_password(password)
    encoded = mint_hash(password)
    db = _connect(db_path)
    try:
        with db:
            cur = db.execute(
                "UPDATE accounts SET password_hash=? WHERE username=?",
                (encoded, name))
            matched = cur.rowcount
        if matched != 1:
            raise AccountNotFound(
                f"no account named {name!r} in {db_path}: nothing changed")
    finally:
        db.close()
    return name


def create_account(db_path: Path, username: str, password: str,
                   role: str | None = None) -> dict[str, str]:
    """Create an account; return the stored row's public fields.

    Server parity: when ``role`` is None the FIRST-ever account becomes
    'owner' and every later one 'member' (the UNIQUE COLLATE NOCASE index
    is the race-safe duplicate gate — no check-then-act pre-SELECT). A
    duplicate raises AccountExists and writes nothing.
    """
    name = username.strip().lower()
    if not _USERNAME_RE.match(name):
        raise AccountInputError(
            f"invalid username {name!r}: expected 3..32 chars [a-z0-9_-], "
            "starting with alnum (same rule as board registration)")
    if role is not None and role not in ROLES:
        raise AccountInputError(f"invalid role {role!r}: expected owner|member")
    _validate_password(password)
    encoded = mint_hash(password)
    db = _connect(db_path)
    try:
        with db:
            if role is None:
                role = ("member" if db.execute(
                    "SELECT 1 FROM accounts LIMIT 1").fetchone() else "owner")
            created = _now()
            try:
                db.execute(
                    "INSERT INTO accounts (username, password_hash, role, "
                    "created_at, last_login_at) VALUES (?,?,?,?,?)",
                    (name, encoded, role, created, ""))
            except sqlite3.IntegrityError as exc:
                raise AccountExists(
                    f"username {name!r} is already registered: nothing written"
                ) from exc
    finally:
        db.close()
    return {"username": name, "role": role, "created_at": created}


def list_accounts(db_path: Path) -> list[dict[str, str]]:
    """username/role/created_at/last_login_at ordered by id. Hash material
    is deliberately not selected."""
    db = _connect(db_path)
    try:
        rows = db.execute(
            "SELECT username, role, created_at, last_login_at "
            "FROM accounts ORDER BY id").fetchall()
    finally:
        db.close()
    return [dict(row) for row in rows]


def format_accounts_table(rows: list[dict[str, str]]) -> str:
    """Aligned plain-text table; no hashes, no paging, no color."""
    headers = ("username", "role", "created_at", "last_login_at")
    if not rows:
        return "(no accounts)"
    cells = [[str(row[h]) for h in headers] for row in rows]
    widths = [max(len(h), *(len(r[i]) for r in cells))
              for i, h in enumerate(headers)]
    out = ["  ".join(h.ljust(w) for h, w in zip(headers, widths)),
           "  ".join("-" * w for w in widths)]
    out.extend("  ".join(c.ljust(w) for c, w in zip(row, widths))
               for row in cells)
    return "\n".join(out)


def service_active(service: str = BOARD_SERVICE) -> bool | None:
    """True/False from ``systemctl --user is-active``; None when systemctl
    is unavailable or timed out (foreign environment) — callers then skip
    the warning instead of failing the account operation."""
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "is-active", service],
            capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.returncode == 0 and proc.stdout.strip() == "active"


def restart_service(service: str = BOARD_SERVICE) -> None:
    """``systemctl --user restart`` — only ever called behind the
    explicit --restart-service flag."""
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "restart", service],
            capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ServiceControlError(
            f"systemctl --user restart {service} failed: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or "exit code 1"
        raise ServiceControlError(
            f"systemctl --user restart {service} failed: {detail}")
