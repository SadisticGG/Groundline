import os
from collections.abc import AsyncIterator

import pytest

from evals.database import temporary_database
from groundline.config import Settings
from groundline.db import Pool
from groundline.documents import Documents
from groundline.embeddings import OfflineEmbedder
from groundline.screening import OfflineScreener
from groundline.worker import Worker


@pytest.fixture
async def pool() -> AsyncIterator[Pool]:
    """A migrated database of its own for each test."""
    url = os.environ.get("GROUNDLINE_TEST_DATABASE_URL")
    if not url:
        if os.environ.get("CI"):
            pytest.fail("GROUNDLINE_TEST_DATABASE_URL must be set in CI")
        pytest.skip("GROUNDLINE_TEST_DATABASE_URL is not set")
    async with temporary_database(url) as p:
        yield p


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
    return Worker(documents, embedder, OfflineScreener(), settings)
