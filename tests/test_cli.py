"""CLI contour (card cli-board-utility): account legs + serve arg parsing.

Every test runs against a THROWAWAY sqlite database with the REAL
accounts schema (server/store.py migration verbatim) — the board's live
data dir is never touched: DB resolution goes through explicit
``environ`` mappings, password input through the ``prompt`` seam, and
hashing reuses ``server.security`` so the CLI/server hash envelope stays
locked together. Serve is covered at the parser level only (no server
is ever started here).
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cli import __main__ as cli_main
from cli import account
from cli.envfile import load_env_file, parse_env_file
from cli.errors import (
    AccountExists,
    AccountInputError,
    AccountNotFound,
    EnvFileError,
    PasswordPolicyError,
)
from cli.serve import DEFAULT_ENV_FILE, DEFAULT_HOST, DEFAULT_PORT
from server.security import verify_password

# The REAL accounts table, verbatim from server/store.py.
_ACCOUNTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'owner'
                  CHECK (role IN ('owner','member')),
    created_at    TEXT NOT NULL,
    last_login_at TEXT NOT NULL DEFAULT ''
)
"""


def _make_db(tmp_path: Path, *, seeded: bool) -> Path:
    """Throwaway board DB with the real schema; the seeded variant carries
    one owner row with real stamps (NOT NULL honored). The file is named
    exactly board.db so VESMARO_DATA=<tmp dir> resolves to it."""
    path = tmp_path / "board.db"
    db = sqlite3.connect(path)
    db.execute(_ACCOUNTS_SCHEMA)
    if seeded:
        db.execute(
            "INSERT INTO accounts (username, password_hash, role, "
            "created_at, last_login_at) VALUES (?,?,?,?,?)",
            ("owner", account.mint_hash("seed-password-1"), "owner",
             "2026-11-01T00:00:00+00:00", "2026-11-01T12:00:00+00:00"))
    db.commit()
    db.close()
    return path


@pytest.fixture()
def db_path(tmp_path):
    return _make_db(tmp_path, seeded=True)


@pytest.fixture()
def empty_db_path(tmp_path):
    return _make_db(tmp_path, seeded=False)


def _password_hash(db_path: Path, username: str) -> str:
    db = sqlite3.connect(db_path)
    try:
        return db.execute(
            "SELECT password_hash FROM accounts WHERE username=?",
            (username,)).fetchone()[0]
    finally:
        db.close()


def _count(db_path: Path) -> int:
    db = sqlite3.connect(db_path)
    try:
        return db.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
    finally:
        db.close()


def _scripted_prompt(responses: dict[str, str]):
    """A prompt seam returning a canned answer per prompt text; an
    unexpected prompt is a test failure, not a silent hang."""
    def read(prompt: str) -> str:
        assert prompt in responses, f"unexpected prompt: {prompt!r}"
        return responses[prompt]
    return read


# ------------------------------------------------------------ hash envelope

def test_hash_and_verify_roundtrip():
    encoded = account.mint_hash("correct horse battery staple")
    assert encoded.startswith("scrypt$")
    assert verify_password("correct horse battery staple", encoded)
    assert not verify_password("wrong password", encoded)


# ------------------------------------------------------------------- create

def test_create_then_list(db_path):
    row = account.create_account(db_path, "  Alice ", "alice-password-1")
    # stored lowercase, default role member (an owner already exists)
    assert row == {"username": "alice", "role": "member",
                   "created_at": row["created_at"]}
    assert row["created_at"].endswith("+00:00")  # store _now() parity
    rows = account.list_accounts(db_path)
    assert [r["username"] for r in rows] == ["owner", "alice"]
    # public fields only — hash material never leaves the DB layer
    assert all(set(r) == {"username", "role", "created_at", "last_login_at"}
               for r in rows)
    # server parity: a fresh account has never logged in
    assert rows[1]["last_login_at"] == ""
    table = account.format_accounts_table(rows)
    assert "alice" in table and "password_hash" not in table


def test_create_duplicate_refused_nocase(db_path):
    account.create_account(db_path, "alice", "alice-password-1")
    with pytest.raises(AccountExists):
        account.create_account(db_path, "alice", "other-password-2")
    with pytest.raises(AccountExists):  # UNIQUE COLLATE NOCASE
        account.create_account(db_path, "ALICE", "other-password-2")
    assert _count(db_path) == 2  # owner seed + the one alice


def test_create_first_account_derives_owner(empty_db_path):
    first = account.create_account(empty_db_path, "bootstrap", "bootstrap-pw-1")
    second = account.create_account(empty_db_path, "next", "next-password-1")
    assert first["role"] == "owner"
    assert second["role"] == "member"


@pytest.mark.parametrize("bad", ["ab", "-lead", "has space", "with.dot",
                                 "x" * 33, ""])
def test_create_invalid_username_refused(db_path, bad):
    with pytest.raises(AccountInputError):
        account.create_account(db_path, bad, "irrelevant-password-1")
    assert _count(db_path) == 1  # nothing written


def test_create_invalid_role_refused_before_hashing(db_path):
    with pytest.raises(AccountInputError):
        account.create_account(db_path, "eve", "eve-password-12345",
                               role="admin")
    assert _count(db_path) == 1


# ----------------------------------------------------------- reset-password

def test_reset_password_updates_hash(db_path):
    old_hash = _password_hash(db_path, "owner")
    name = account.reset_password(db_path, "OWNER", "brand-new-pw-1")  # NOCASE
    assert name == "owner"
    new_hash = _password_hash(db_path, "owner")
    assert new_hash != old_hash
    assert verify_password("brand-new-pw-1", new_hash)
    assert not verify_password("seed-password-1", new_hash)
    # last_login_at is "last login", not "last password change" — untouched
    db = sqlite3.connect(db_path)
    try:
        stamp = db.execute("SELECT last_login_at FROM accounts "
                           "WHERE username='owner'").fetchone()[0]
    finally:
        db.close()
    assert stamp == "2026-11-01T12:00:00+00:00"


def test_reset_password_idempotent(db_path):
    account.reset_password(db_path, "owner", "same-password-8")
    account.reset_password(db_path, "owner", "same-password-8")
    assert verify_password("same-password-8", _password_hash(db_path, "owner"))


def test_reset_unknown_username_honest_error(db_path):
    with pytest.raises(AccountNotFound):
        account.reset_password(db_path, "ghost", "whatever-password-1")
    assert _count(db_path) == 1


def test_reset_short_password_refused_no_write(db_path):
    with pytest.raises(PasswordPolicyError):
        account.reset_password(db_path, "owner", "short7!")
    assert verify_password("seed-password-1", _password_hash(db_path, "owner"))


# ------------------------------------------------- db resolution + env file

def test_resolve_db_path_env_and_default():
    assert account.resolve_db_path(
        {"VESMARO_DATA": "/tmp/scratch"}) == Path("/tmp/scratch/board.db")
    assert account.resolve_db_path({}) == (
        account.DEFAULT_DATA_DIR / account.DB_FILENAME)


def test_connect_missing_db_no_implicit_create(tmp_path):
    from cli.errors import DataDirError

    with pytest.raises(DataDirError):
        account.list_accounts(tmp_path / "absent" / "board.db")
    # sqlite3.connect would have silently created the file — the CLI must not
    assert not (tmp_path / "absent" / "board.db").exists()


def test_envfile_parse_and_apply_overrides(tmp_path):
    env_file = tmp_path / "board.env"
    env_file.write_text(
        "# comment\n"
        "\n"
        "VESMARO_DATA=/tmp/scratch\n"
        "export VESMARO_HOST='box.internal'\n"
        'VESMARO_QUOTED="spaced value ok"\n',
        encoding="utf-8")
    env: dict[str, str] = {"VESMARO_DATA": "pre-existing"}
    pairs = load_env_file(env_file, environ=env)
    assert env["VESMARO_DATA"] == "/tmp/scratch"  # set-a: file overrides env
    assert env["VESMARO_HOST"] == "box.internal"
    assert env["VESMARO_QUOTED"] == "spaced value ok"
    assert [k for k, _ in pairs] == [
        "VESMARO_DATA", "VESMARO_HOST", "VESMARO_QUOTED"]


def test_envfile_fails_closed_on_shell_metacharacters(tmp_path):
    with pytest.raises(EnvFileError):  # $ expansion the shell would do
        parse_env_file("TOKEN=$OTHER\n")
    with pytest.raises(EnvFileError):  # unquoted whitespace would split
        parse_env_file("VALUE=two words\n")
    with pytest.raises(EnvFileError):  # not a KEY=value line
        parse_env_file("just-a-word\n")
    with pytest.raises(EnvFileError):  # unterminated quote
        parse_env_file("VALUE='open\n")


def test_envfile_missing_file(tmp_path):
    with pytest.raises(EnvFileError):
        load_env_file(tmp_path / "absent.env", environ={})


# ------------------------------------------------------- main() + serve arg

def test_main_reset_exit_codes_on_tmp_db(db_path, monkeypatch):
    environ = {"VESMARO_DATA": str(db_path.parent)}
    monkeypatch.setattr(account, "DEFAULT_DATA_DIR", db_path.parent)
    prompt = _scripted_prompt({
        cli_main._RESET_NEW_PROMPT: "main-level-pw-9",
        cli_main._RESET_REPEAT_PROMPT: "main-level-pw-9",
    })
    assert cli_main.main(
        ["account", "reset-password", "--username", "owner"],
        environ=environ, prompt=prompt) == 0
    assert verify_password("main-level-pw-9", _password_hash(db_path, "owner"))

    # mismatch -> exit 1, hash unchanged
    prompt = _scripted_prompt({
        cli_main._RESET_NEW_PROMPT: "first-password-1",
        cli_main._RESET_REPEAT_PROMPT: "second-password-2",
    })
    assert cli_main.main(
        ["account", "reset-password", "--username", "owner"],
        environ=environ, prompt=prompt) == 1
    assert verify_password("main-level-pw-9", _password_hash(db_path, "owner"))

    # unknown account -> exit 1
    prompt = _scripted_prompt({
        cli_main._RESET_NEW_PROMPT: "whatever-password-1",
        cli_main._RESET_REPEAT_PROMPT: "whatever-password-1",
    })
    assert cli_main.main(
        ["account", "reset-password", "--username", "ghost"],
        environ=environ, prompt=prompt) == 1


def test_main_create_and_list_exit_codes(empty_db_path, capsys):
    environ = {"VESMARO_DATA": str(empty_db_path.parent)}
    prompt = _scripted_prompt({
        "Password for 'boss' (hidden input): ": "boss-password-9",
    })
    assert cli_main.main(["account", "create", "--username", "Boss"],
                         environ=environ, prompt=prompt) == 0
    assert cli_main.main(["account", "list"], environ=environ) == 0
    out = capsys.readouterr().out
    assert "boss" in out and "owner" in out
    assert "password_hash" not in out
    # duplicate through main() -> exit 1
    prompt = _scripted_prompt({
        "Password for 'boss' (hidden input): ": "again-password-9",
    })
    assert cli_main.main(["account", "create", "--username", "boss"],
                         environ=environ, prompt=prompt) == 1


def test_main_list_missing_db_exit_1(tmp_path):
    assert cli_main.main(
        ["account", "list"],
        environ={"VESMARO_DATA": str(tmp_path / "nowhere")}) == 1


def test_serve_parser_defaults():
    args = cli_main.build_parser().parse_args(["serve"])
    assert args.env_file == DEFAULT_ENV_FILE
    assert args.host == DEFAULT_HOST == "0.0.0.0"
    assert args.port == DEFAULT_PORT == 8140


def test_serve_parser_overrides(tmp_path):
    env_file = tmp_path / "other.env"
    args = cli_main.build_parser().parse_args(
        ["serve", "--env-file", str(env_file),
         "--host", "127.0.0.1", "--port", "9000"])
    assert args.env_file == env_file
    assert args.host == "127.0.0.1"
    assert args.port == 9000
