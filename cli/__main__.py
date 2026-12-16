"""Entry point: ``python3 -m cli`` / ``scripts/vesma-eyes``.

Doctrine CR-039: subcommand = WHAT, flag = HOW. Exit codes: 0 success,
1 handled failure (CliError), 2 argparse usage error (argparse's own
convention). Output never carries secrets: passwords are read via
getpass, hashes never printed, env values never echoed.
"""
from __future__ import annotations

import argparse
import getpass
import sys

from . import account, serve
from .errors import CliError, PasswordPolicyError

PROG = "vesma-eyes"

_RESET_NEW_PROMPT = "New password (hidden input): "
_RESET_REPEAT_PROMPT = "Repeat: "


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG, description="vesma-eyes board CLI (serve / account admin)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    serve_parser = serve.add_serve_parser(sub)
    serve_parser.set_defaults(func=_cmd_serve)

    acc = sub.add_parser(
        "account",
        help="account administration (local admin only; DB = $VESMARO_DATA/board.db)")
    acc_sub = acc.add_subparsers(dest="account_command", required=True,
                                 metavar="COMMAND")

    reset = acc_sub.add_parser(
        "reset-password", help="set a new password for an existing account")
    reset.add_argument("--username", required=True,
                       help="account username (case-insensitive)")
    reset.add_argument(
        "--restart-service", action="store_true",
        help=f"also run `systemctl --user restart {account.BOARD_SERVICE}` "
             "after the change (never done without this flag)")
    reset.set_defaults(func=_cmd_reset_password)

    create = acc_sub.add_parser("create", help="create an account")
    create.add_argument(
        "--username", required=True,
        help="3..32 chars [a-z0-9_-], starts with alnum, stored lowercase")
    create.add_argument(
        "--role", choices=account.ROLES, default=None,
        help="owner|member (default: first-ever account -> owner, later -> member)")
    create.set_defaults(func=_cmd_create)

    listing = acc_sub.add_parser(
        "list", help="list accounts: username/role/created_at/last_login_at (no hashes)")
    listing.set_defaults(func=_cmd_list)
    return parser


def _default_prompt(prompt: str) -> str:
    """Hidden terminal input; the injection seam tests use instead."""
    return getpass.getpass(prompt)


def _cmd_serve(args: argparse.Namespace, *, environ: dict[str, str] | None,
               prompt=None) -> None:
    # serve operates on the REAL process env (uvicorn imports server.app
    # in-process); `environ`/`prompt` seams exist for the account legs.
    serve.run(args)


def _cmd_reset_password(args: argparse.Namespace, *,
                        environ: dict[str, str] | None, prompt=None) -> None:
    read = prompt or _default_prompt
    password = read(_RESET_NEW_PROMPT)
    repeat = read(_RESET_REPEAT_PROMPT)
    if password != repeat:
        raise PasswordPolicyError("passwords do not match; nothing changed")
    db_path = account.resolve_db_path(environ)
    name = account.reset_password(db_path, args.username, password)
    print(f"password updated for {name!r} (db: {db_path})")
    if args.restart_service:
        account.restart_service()
        print(f"restarted {account.BOARD_SERVICE}")
        return
    if account.service_active():
        print(f"NOTE: {account.BOARD_SERVICE} is running; the new password "
              "applies to new logins. Re-run with --restart-service to "
              "restart the board now.")


def _cmd_create(args: argparse.Namespace, *, environ: dict[str, str] | None,
                prompt=None) -> None:
    read = prompt or _default_prompt
    db_path = account.resolve_db_path(environ)
    name = args.username.strip().lower()
    password = read(f"Password for {name!r} (hidden input): ")
    row = account.create_account(db_path, args.username, password, args.role)
    print(f"created {row['username']!r} role={row['role']} "
          f"created_at={row['created_at']} (db: {db_path})")


def _cmd_list(args: argparse.Namespace, *, environ: dict[str, str] | None,
              prompt=None) -> None:
    db_path = account.resolve_db_path(environ)
    print(account.format_accounts_table(account.list_accounts(db_path)))


def main(argv: list[str] | None = None, *,
         environ: dict[str, str] | None = None,
         prompt=None) -> int:
    """Run one CLI invocation; return the process exit code.

    ``environ`` and ``prompt`` are injection seams for tests (real runs
    use os.environ and getpass).
    """
    args = build_parser().parse_args(argv)
    try:
        args.func(args, environ=environ, prompt=prompt)
    except CliError as exc:
        print(f"{PROG}: error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
