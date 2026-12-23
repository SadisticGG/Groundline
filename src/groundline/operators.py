"""Operators: accounts, passwords and sessions.

    python -m groundline.operators add olga --name Olga --role approver
    python -m groundline.operators password olga
    python -m groundline.operators disable olga

A password is asked for, or taken from GROUNDLINE_OPERATOR_PASSWORD.
"""

import argparse
import asyncio
import getpass
import hashlib
import hmac
import os
import secrets
import sys
from datetime import timedelta
from typing import Literal
from uuid import UUID

from psycopg.rows import class_row
from pydantic import BaseModel

from groundline.config import Settings
from groundline.db import Pool, create_pool, migrate

SESSION = timedelta(hours=12)
MIN_PASSWORD = 10

type Role = Literal["agent", "approver"]


class Operator(BaseModel):
    id: UUID
    login: str
    name: str
    role: Role


class Operators:
    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    async def add(self, login: str, name: str, role: Role, password: str) -> bool:
        """False if the login is taken; nothing is changed then."""
        hashed = await asyncio.to_thread(hash_password, password)
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO operators (login, name, role, password_hash) VALUES (%s, %s, %s, %s)"
                " ON CONFLICT (login) DO NOTHING",
                [login.lower(), name, role, hashed],
            )
            return cur.rowcount > 0

    async def set_password(self, login: str, password: str) -> bool:
        hashed = await asyncio.to_thread(hash_password, password)
        return await self._change(login, "password_hash = %s", hashed)

    async def disable(self, login: str) -> bool:
        return await self._change(login, "disabled = %s", True)

    async def _change(self, login: str, assignment: str, value: object) -> bool:
        """Change an account and end its sessions."""
        async with self._pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                f"UPDATE operators SET {assignment} WHERE login = %s RETURNING id",  # noqa: S608
                [value, login.lower()],
            )
            row = await cur.fetchone()
            if row is None:
                return False
            await conn.execute("DELETE FROM operator_sessions WHERE operator_id = %s", [row["id"]])
            return True

    async def sign_in(self, login: str, password: str) -> tuple[Operator, str] | None:
        """The operator and a new session token, or None."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id, login, name, role, password_hash FROM operators"
                " WHERE login = %s AND NOT disabled",
                [login.lower()],
            )
            row = await cur.fetchone()
        # An unknown login takes as long as a wrong password.
        known = row["password_hash"] if row else _NOBODY
        if not await asyncio.to_thread(_matches, password, known) or row is None:
            return None
        token = secrets.token_urlsafe(32)
        async with self._pool.connection() as conn:
            await conn.execute("DELETE FROM operator_sessions WHERE expires_at <= now()")
            await conn.execute(
                "INSERT INTO operator_sessions VALUES (%s, %s, now() + %s)",
                [digest(token), row["id"], SESSION],
            )
        return Operator.model_validate(row, extra="ignore"), token

    async def of_session(self, token: str) -> Operator | None:
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=class_row(Operator))
            await cur.execute(
                "SELECT o.id, o.login, o.name, o.role FROM operator_sessions s"
                " JOIN operators o ON o.id = s.operator_id"
                " WHERE s.token_hash = %s AND s.expires_at > now() AND NOT o.disabled",
                [digest(token)],
            )
            return await cur.fetchone()

    async def sign_out(self, token: str) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "DELETE FROM operator_sessions WHERE token_hash = %s", [digest(token)]
            )


def digest(token: str) -> bytes:
    """What is stored of a random token. It has enough entropy to need no salt."""
    return hashlib.sha256(token.encode()).digest()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    return f"{salt.hex()}${_scrypt(password, salt).hex()}"


def _matches(password: str, stored: str) -> bool:
    salt, expected = stored.split("$")
    return hmac.compare_digest(_scrypt(password, bytes.fromhex(salt)), bytes.fromhex(expected))


def _scrypt(password: str, salt: bytes) -> bytes:
    raw = password.encode("utf-8", "surrogatepass")
    return hashlib.scrypt(raw, salt=salt, n=2**15, r=8, p=1, maxmem=64 * 1024 * 1024)


_NOBODY = f"{'00' * 16}${'00' * 64}"


def _password() -> str:
    password = os.environ.get("GROUNDLINE_OPERATOR_PASSWORD") or getpass.getpass()
    if len(password) < MIN_PASSWORD:
        sys.exit(f"The password must have at least {MIN_PASSWORD} characters.")
    return password


async def _main() -> int:
    parser = argparse.ArgumentParser(prog="groundline.operators")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add")
    add.add_argument("--name", required=True, help="shown to customers")
    add.add_argument("--role", choices=["agent", "approver"], default="agent")
    for command in (add, commands.add_parser("password"), commands.add_parser("disable")):
        command.add_argument("login")
    args = parser.parse_args()
    settings = Settings()  # type: ignore[call-arg]  # filled from the environment
    async with create_pool(settings.database_url.get_secret_value(), max_size=1) as pool:
        await migrate(pool)
        operators = Operators(pool)
        if args.command == "add":
            created = await operators.add(args.login, args.name, args.role, _password())
            print(f"{args.login}: {'added' if created else 'exists already, not changed'}")
            return 0
        if args.command == "password":
            found = await operators.set_password(args.login, _password())
        else:
            found = await operators.disable(args.login)
        print(f"{args.login}: {'done' if found else 'no such operator'}")
        return 0 if found else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
