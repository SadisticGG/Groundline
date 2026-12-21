import os
from collections.abc import AsyncIterator
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from groundline.config import Settings
from groundline.db import Pool, create_pool, migrate
from groundline.documents import Documents
from groundline.embeddings import OfflineEmbedder
from groundline.worker import Worker


@pytest.fixture
async def pool() -> AsyncIterator[Pool]:
    """A migrated database of its own for each test."""
    url = os.environ.get("GROUNDLINE_TEST_DATABASE_URL")
    if not url:
        if os.environ.get("CI"):
            pytest.fail("GROUNDLINE_TEST_DATABASE_URL must be set in CI")
        pytest.skip("GROUNDLINE_TEST_DATABASE_URL is not set")
    name = f"groundline_test_{uuid4().hex}"
    admin = await psycopg.AsyncConnection.connect(url, autocommit=True)
    async with admin:
        await admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            async with create_pool(make_conninfo(url, dbname=name)) as p:
                await migrate(p)
                yield p
        finally:
            await admin.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
            )


@pytest.fixture
def settings() -> Settings:
    return Settings(database_url="postgresql://unused", api_token="test-token-0123456789")  # type: ignore[arg-type]


@pytest.fixture
def embedder() -> OfflineEmbedder:
    return OfflineEmbedder()


@pytest.fixture
def documents(pool: Pool) -> Documents:
    return Documents(pool)


@pytest.fixture
def worker(documents: Documents, embedder: OfflineEmbedder, settings: Settings) -> Worker:
    return Worker(documents, embedder, settings)
