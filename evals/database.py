"""A migrated database that lives as long as one test or one eval run."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from groundline.db import Pool, create_pool, migrate


@asynccontextmanager
async def temporary_database(url: str) -> AsyncIterator[Pool]:
    name = sql.Identifier(f"groundline_test_{uuid4().hex}")
    async with await psycopg.AsyncConnection.connect(url, autocommit=True) as admin:
        await admin.execute(sql.SQL("CREATE DATABASE {}").format(name))
        try:
            async with create_pool(make_conninfo(url, dbname=name.as_string().strip('"'))) as pool:
                await migrate(pool)
                yield pool
        finally:
            await admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(name))
