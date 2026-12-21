import asyncio

import pytest
from pydantic import ValidationError

from groundline.config import Settings
from groundline.db import Pool, migrate


def settings(**values: object) -> Settings:
    return Settings(**{"database_url": "postgresql://x", "api_token": "a" * 16} | values)  # type: ignore[arg-type]


async def test_migrate_twice_and_concurrently(pool: Pool) -> None:
    await asyncio.gather(migrate(pool), migrate(pool), migrate(pool))
    async with pool.connection() as conn:
        row = await (await conn.execute("SELECT count(*) AS n FROM schema_migrations")).fetchone()
    assert row and row["n"] >= 1


def test_short_token_is_rejected() -> None:
    with pytest.raises(ValidationError):
        settings(api_token="short")


def test_openai_provider_needs_a_key() -> None:
    with pytest.raises(ValidationError, match="GROUNDLINE_CHAT_API_KEY"):
        settings(chat_provider="openai")
    assert settings(chat_provider="openai", chat_api_key="k").chat_provider == "openai"
