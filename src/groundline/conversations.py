"""Conversations with customers."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from psycopg.rows import class_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from groundline.answers import Citation
from groundline.db import Pool


class Message(BaseModel):
    id: int
    role: Literal["customer", "assistant"]
    text: str
    citations: list[Citation] = []
    # The action this message is about.
    action_id: UUID | None = None
    created_at: datetime


class Conversation(BaseModel):
    id: UUID
    customer_id: str | None
    created_at: datetime


class Conversations:
    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    async def create(self, customer_id: str | None) -> Conversation:
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=class_row(Conversation))
            await cur.execute(
                "INSERT INTO conversations (customer_id) VALUES (%s)"
                " RETURNING id, customer_id, created_at",
                [customer_id],
            )
            created = await cur.fetchone()
        assert created  # noqa: S101  # an INSERT without conditions returns its row
        return created

    async def get(self, id: UUID) -> Conversation | None:
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=class_row(Conversation))
            await cur.execute(
                "SELECT id, customer_id, created_at FROM conversations WHERE id = %s", [id]
            )
            return await cur.fetchone()

    async def messages(self, id: UUID, *, last: int = 200) -> list[Message]:
        """The newest messages, oldest first."""
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=class_row(Message))
            await cur.execute(
                "SELECT id, role, text, citations, action_id, created_at FROM messages"
                " WHERE conversation_id = %s ORDER BY id DESC LIMIT %s",
                [id, last],
            )
            return (await cur.fetchall())[::-1]

    async def begin(self, id: UUID) -> bool:
        """Reserve the conversation for one reply. False if one is being written."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE conversations SET busy_until = now() + interval '5 minutes'"
                " WHERE id = %s AND (busy_until IS NULL OR busy_until < now())",
                [id],
            )
            return cur.rowcount > 0

    async def end(self, id: UUID) -> None:
        async with self._pool.connection() as conn:
            await conn.execute("UPDATE conversations SET busy_until = NULL WHERE id = %s", [id])

    async def add_exchange(
        self, id: UUID, question: str, reply: str, citations: list[Citation], action_id: UUID | None
    ) -> None:
        """Store a question together with its reply, so neither is ever alone."""
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute(
                "INSERT INTO messages (conversation_id, role, text) VALUES (%s, 'customer', %s)",
                [id, question],
            )
            await conn.execute(
                "INSERT INTO messages (conversation_id, role, text, citations, action_id)"
                " VALUES (%s, 'assistant', %s, %s, %s)",
                [id, reply, Jsonb([c.model_dump(mode="json") for c in citations]), action_id],
            )
