"""Connection pool and schema migrations."""

import re
from importlib import resources

from psycopg import AsyncConnection, sql
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool

type Pool = AsyncConnectionPool[AsyncConnection[DictRow]]

_MIGRATION_LOCK = 7_203_114  # arbitrary, shared by every process that migrates


def create_pool(url: str, *, max_size: int = 10) -> Pool:
    """Return a pool that is not open yet: use it as `async with`."""
    return AsyncConnectionPool(
        url,
        min_size=1,
        max_size=max_size,
        open=False,
        connection_class=AsyncConnection[DictRow],
        kwargs={"row_factory": dict_row},
    )


def _migrations() -> list[tuple[int, str]]:
    files = resources.files("groundline").joinpath("migrations").iterdir()
    found = [(int(m[1]), f.read_text("utf-8")) for f in files if (m := re.match(r"(\d+)_", f.name))]
    return sorted(found)


async def migrate(pool: Pool) -> None:
    """Apply missing migrations. Safe to run from several processes at once."""
    async with pool.connection() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(%s)", [_MIGRATION_LOCK])
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " version integer PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        rows = await (await conn.execute("SELECT version FROM schema_migrations")).fetchall()
        done = {r["version"] for r in rows}
        for version, body in _migrations():
            if version not in done:
                await conn.execute(sql.SQL(body))  # our own files, not user input
                await conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", [version])
