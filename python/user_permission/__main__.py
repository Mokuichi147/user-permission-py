"""`python -m user_permission` / `user-permission` CLI entrypoint.

The full-featured CLI lives in the Rust binary (``cargo install user-permission``).
This Python entrypoint provides ``serve``, which delegates to
``user_permission.serve(...)``, and ``create-admin`` for the first administrator.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys
from pathlib import Path

from . import Database, serve


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="user-permission",
        description="UserPermission – centralized user & group management",
    )
    sub = parser.add_subparsers(dest="command")

    serve_cmd = sub.add_parser("serve", help="Start the HTTP server")
    serve_cmd.add_argument("--host", default="127.0.0.1")
    serve_cmd.add_argument("--port", type=int, default=8000)
    serve_cmd.add_argument("--database", default="user_permission.db")
    serve_cmd.add_argument("--secret", default="secret.key")
    serve_cmd.add_argument("--prefix", default="")
    serve_cmd.add_argument("--webui", action="store_true")
    serve_cmd.add_argument("--webui-prefix", default="/ui")
    serve_cmd.add_argument(
        "--allow-registration",
        action="store_true",
        help="Accept sign-ups without authentication (refused until an "
        "administrator exists)",
    )

    admin_cmd = sub.add_parser(
        "create-admin",
        help="Create the first administrator directly in the database",
        description="The password is prompted for on a terminal, or read as one "
        "line from standard input otherwise. An existing user is promoted and "
        "keeps its password. Fails when an active administrator already exists.",
    )
    admin_cmd.add_argument("--username", default="admin")
    admin_cmd.add_argument("--display-name", default="")
    admin_cmd.add_argument("--database", default="user_permission.db")
    return parser


def _read_new_password() -> str:
    # Never taken as an argument: that would leak into shell history and `ps`.
    if sys.stdin.isatty():
        password = getpass.getpass("Password: ")
        if getpass.getpass("Confirm password: ") != password:
            raise ValueError("passwords do not match")
        return password
    return sys.stdin.readline().rstrip("\r\n")


async def _create_admin(database: str, username: str, display_name: str) -> str:
    # Path keeps this local-only: a URL would otherwise select the relay backend.
    async with Database(Path(database)) as db:
        already = "an active administrator already exists; ask them to grant access"
        if not await db.needs_admin_bootstrap():
            raise ValueError(already)
        exists = await db.users.get_by_username(username) is not None
        password = "" if exists else _read_new_password()
        if await db.bootstrap_admin_if_needed(username, password, display_name) is None:
            raise ValueError(already)
    if exists:
        return f"existing user '{username}' is now an administrator (password unchanged)"
    return f"administrator '{username}' created"


def main() -> None:
    args = _build_parser().parse_args()
    if args.command == "create-admin":
        try:
            message = asyncio.run(
                _create_admin(args.database, args.username, args.display_name)
            )
        except (ValueError, RuntimeError) as e:
            sys.exit(f"error: {e}")
        print(message)
        return
    if args.command != "serve":
        _build_parser().print_help()
        sys.exit(1)

    # `serve(...)` calls into pyo3-async-runtimes which captures the running
    # asyncio loop at *evaluation* time. Building the awaitable inside an
    # `async def` ensures the loop is running by the time we reach it;
    # `asyncio.run(serve(...))` would fail with `no running event loop`
    # because the awaitable is constructed before `asyncio.run` starts.
    async def _run() -> None:
        await serve(
            host=args.host,
            port=args.port,
            database=args.database,
            secret=args.secret,
            prefix=args.prefix,
            webui=args.webui,
            webui_prefix=args.webui_prefix,
            allow_registration=args.allow_registration,
        )

    asyncio.run(_run())


if __name__ == "__main__":
    main()
