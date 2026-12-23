"""Conversations with customers.

Every channel stores what a customer writes with `receive` and shows whatever
appears in the conversation. Who answers is a matter of its state:

    bot ──(asked for a person, or the assistant failed)──▶ waiting
     ▲ │                                                      │
     │ └──────────────(an operator takes it)──▶ human ◀───────┘
     └──────────────(the operator gives it back)──┘
"""

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import DictRow, class_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from groundline.answers import Citation, is_russian
from groundline.db import Pool
from groundline.operators import Operator, digest

LEASE = timedelta(minutes=5)
MAX_FAILURES = 3
_HISTORY = 30

type Channel = Literal["api", "web", "telegram"]
type State = Literal["bot", "waiting", "human"]

_CALLED = (
    "I have asked a colleague to join. They will answer here.",
    "Я позвал коллегу. Он ответит здесь.",
)
_BROKEN = (
    "Sorry, I cannot answer right now. I have asked a colleague to join. They will answer here.",
    "Извините, сейчас я не могу ответить. Я позвал коллегу, он ответит здесь.",
)


class Message(BaseModel):
    id: int
    role: Literal["customer", "assistant", "operator"]
    # The operator's name.
    author: str | None = None
    text: str
    citations: list[Citation] = []
    # The action this message is about.
    action_id: UUID | None = None
    created_at: datetime


class Conversation(BaseModel):
    id: UUID
    customer_id: str | None
    channel: Channel = "api"
    state: State = "bot"
    # The operator who has it.
    operator_id: UUID | None = None
    operator: str | None = None
    # The assistant owes a reply.
    replying: bool = False
    created_at: datetime


class Summary(Conversation):
    last_text: str
    last_role: str
    last_at: datetime
    pending_actions: int


@dataclass(frozen=True, slots=True)
class Turn:
    """Customer messages to be answered."""

    conversation: Conversation
    history: list[Message]
    question: str
    last_id: int
    # When the first of them was written.
    asked_at: datetime | None
    claim: int
    failures: int


_COLUMNS = (
    "c.id, c.customer_id, c.channel, c.state, c.operator_id, o.name AS operator,"
    " c.reply_after IS NOT NULL AS replying, c.created_at"
)
_FROM = "FROM conversations c LEFT JOIN operators o ON o.id = c.operator_id"


class Conversations:
    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    async def create(self, customer_id: str | None, channel: Channel = "api") -> tuple[UUID, str]:
        """The id, and the token that lets a browser into this one conversation."""
        token = secrets.token_urlsafe(32)
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO conversations (customer_id, channel, token_hash)"
                " VALUES (%s, %s, %s) RETURNING id",
                [customer_id, channel, digest(token)],
            )
            row = await cur.fetchone()
        assert row  # noqa: S101  # an INSERT without conditions returns its row
        return row["id"], token

    async def get(self, id: UUID) -> Conversation | None:
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=class_row(Conversation))
            await cur.execute(f"SELECT {_COLUMNS} {_FROM} WHERE c.id = %s", [id])
            return await cur.fetchone()

    async def of_token(self, token: str) -> UUID | None:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id FROM conversations WHERE token_hash = %s", [digest(token)]
            )
            row = await cur.fetchone()
        return row["id"] if row else None

    async def messages(self, id: UUID, *, after: int = 0, last: int = 200) -> list[Message]:
        """The newest messages, oldest first."""
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=class_row(Message))
            await cur.execute(
                "SELECT m.id, m.role, o.name AS author, m.text, m.citations, m.action_id,"
                " m.created_at FROM messages m LEFT JOIN operators o ON o.id = m.operator_id"
                " WHERE m.conversation_id = %s AND m.id > %s ORDER BY m.id DESC LIMIT %s",
                [id, after, last],
            )
            return (await cur.fetchall())[::-1]

    async def browse(self, state: State | None, limit: int) -> list[Summary]:
        """Who waits for a person comes first, longest first; then requests to be decided;
        then the most recent."""
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=class_row(Summary))
            await cur.execute(
                f"""
                SELECT {_COLUMNS}, left(m.text, 200) AS last_text, m.role AS last_role,
                       m.created_at AS last_at,
                       p.pending_actions
                {_FROM}
                JOIN LATERAL (SELECT text, role, created_at FROM messages
                    WHERE conversation_id = c.id ORDER BY id DESC LIMIT 1) m ON true
                CROSS JOIN LATERAL (SELECT count(*) AS pending_actions FROM actions
                    WHERE conversation_id = c.id AND status = 'pending') p
                WHERE %(state)s::text IS NULL OR c.state = %(state)s
                ORDER BY c.state <> 'waiting',
                         CASE WHEN c.state = 'waiting' THEN c.updated_at END,
                         p.pending_actions = 0,
                         c.updated_at DESC
                LIMIT %(limit)s
                """,  # noqa: S608  # constant fragments
                {"state": state, "limit": limit},
            )
            return await cur.fetchall()

    async def receive(self, id: UUID, text: str, key: str | None = None) -> bool:
        """Store what the customer wrote. False if `key` has been stored before."""
        async with self._pool.connection() as conn, conn.transaction():
            await _lock(conn, id)
            cur = await conn.execute(
                "INSERT INTO messages (conversation_id, role, text, key)"
                " VALUES (%s, 'customer', %s, %s) ON CONFLICT (conversation_id, key) DO NOTHING",
                [id, text, key],
            )
            if cur.rowcount == 0:
                return False
            await conn.execute(
                "UPDATE conversations SET updated_at = now(), reply_after ="
                " CASE WHEN state = 'bot' THEN coalesce(reply_after, now()) END WHERE id = %s",
                [id],
            )
            return True

    async def claim(self) -> Turn | None:
        """The next customer messages for the assistant to answer."""
        async with self._pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                """
                UPDATE conversations SET reply_after = now() + %s, claims = claims + 1
                WHERE id = (
                    SELECT id FROM conversations WHERE reply_after <= now()
                    ORDER BY reply_after FOR UPDATE SKIP LOCKED LIMIT 1)
                RETURNING id, claims, failures, answered_id
                """,
                [LEASE],
            )
            row = await cur.fetchone()
        if row is None:
            return None
        conversation = await self.get(row["id"])
        assert conversation  # noqa: S101  # conversations are never deleted
        messages = await self.messages(row["id"], last=_HISTORY)
        new = [m for m in messages if m.role == "customer" and m.id > row["answered_id"]]
        return Turn(
            conversation=conversation,
            history=[m for m in messages if m not in new],
            question="\n".join(m.text for m in new)[-2000:],
            last_id=new[-1].id if new else row["answered_id"],
            asked_at=new[0].created_at if new else None,
            claim=row["claims"],
            failures=row["failures"],
        )

    async def answer(
        self, turn: Turn, text: str, citations: list[Citation], action_id: UUID | None
    ) -> bool:
        """Store the assistant's reply. False if somebody else has the conversation by now."""
        async with self._pool.connection() as conn, conn.transaction():
            if not await _lock(conn, turn.conversation.id, turn.claim):
                return False
            await conn.execute(
                """
                UPDATE conversations SET answered_id = %(last)s, failures = 0, updated_at = now(),
                    reply_after = CASE WHEN EXISTS (
                        SELECT 1 FROM messages WHERE conversation_id = %(id)s
                            AND role = 'customer' AND id > %(last)s) THEN now() END
                WHERE id = %(id)s
                """,
                {"id": turn.conversation.id, "last": turn.last_id},
            )
            await conn.execute(
                "INSERT INTO messages (conversation_id, role, text, citations, action_id)"
                " VALUES (%s, 'assistant', %s, %s, %s)",
                [
                    turn.conversation.id,
                    text,
                    Jsonb([c.model_dump(mode="json") for c in citations]),
                    action_id,
                ],
            )
            return True

    async def answer_failed(self, turn: Turn) -> None:
        """Try again later; after too many failures call a person."""
        async with self._pool.connection() as conn, conn.transaction():
            if not await _lock(conn, turn.conversation.id, turn.claim):
                return
            if turn.failures + 1 >= MAX_FAILURES:
                await _hand_over(conn, turn.conversation.id, _BROKEN[is_russian(turn.question)])
                return
            await conn.execute(
                "UPDATE conversations SET failures = failures + 1, reply_after = now() + %s"
                " WHERE id = %s",
                [timedelta(seconds=2 * 4**turn.failures), turn.conversation.id],
            )

    async def call_person(self, id: UUID, *, russian: bool) -> bool:
        """The customer wants a person. False if one is on the way or there already."""
        async with self._pool.connection() as conn, conn.transaction():
            row = await _lock(conn, id)
            if row is None or row["state"] != "bot":
                return False
            await _hand_over(conn, id, _CALLED[russian])
            return True

    async def take(self, id: UUID, operator: Operator) -> bool:
        """Answer instead of the assistant. False if another operator does."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE conversations SET state = 'human', operator_id = %(operator)s,
                    reply_after = NULL, updated_at = now()
                WHERE id = %(id)s AND (state <> 'human' OR operator_id = %(operator)s)
                """,
                {"id": id, "operator": operator.id},
            )
            return cur.rowcount > 0

    async def give_back(self, id: UUID, operator: Operator) -> bool:
        """Leave it to the assistant, which answers from the next message on."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE conversations SET state = 'bot', operator_id = NULL, failures = 0,
                    updated_at = now(), answered_id = coalesce(
                        (SELECT max(id) FROM messages WHERE conversation_id = %(id)s), 0)
                WHERE id = %(id)s AND operator_id = %(operator)s
                """,
                {"id": id, "operator": operator.id},
            )
            return cur.rowcount > 0

    async def write(self, id: UUID, operator: Operator, text: str, key: str | None) -> bool:
        """A message from the operator who has the conversation. False if it is not theirs."""
        async with self._pool.connection() as conn, conn.transaction():
            row = await _lock(conn, id)
            if row is None or row["operator_id"] != operator.id:
                return False
            await conn.execute(
                "INSERT INTO messages (conversation_id, role, operator_id, text, key)"
                " VALUES (%s, 'operator', %s, %s, %s)"
                " ON CONFLICT (conversation_id, key) DO NOTHING",
                [id, operator.id, text, key],
            )
            await conn.execute("UPDATE conversations SET updated_at = now() WHERE id = %s", [id])
            return True

    async def forget(self, days: int) -> int:
        """Delete the messages of conversations that nobody touched for `days`.

        Actions and their log stay: they are the record of what was paid and why."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """
                DELETE FROM messages m USING conversations c
                WHERE c.id = m.conversation_id AND c.updated_at < now() - %s
                  AND NOT EXISTS (SELECT 1 FROM actions a WHERE a.conversation_id = c.id
                      AND a.status IN ('pending', 'approved', 'running', 'unknown'))
                """,
                [timedelta(days=days)],
            )
            return cur.rowcount


async def _lock(
    conn: AsyncConnection[DictRow], id: UUID, claim: int | None = None
) -> DictRow | None:
    """Lock the row until the transaction ends. With `claim`, only if that is the newest one
    and the assistant still has the conversation."""
    cur = await conn.execute(
        "SELECT state, operator_id, claims FROM conversations WHERE id = %s FOR UPDATE", [id]
    )
    row = await cur.fetchone()
    if row and claim is not None and (row["state"] != "bot" or row["claims"] != claim):
        return None
    return row


async def _hand_over(conn: AsyncConnection[DictRow], id: UUID, text: str) -> None:
    await conn.execute(
        "UPDATE conversations SET state = 'waiting', reply_after = NULL, failures = 0,"
        " updated_at = now() WHERE id = %s",
        [id],
    )
    await conn.execute(
        "INSERT INTO messages (conversation_id, role, text) VALUES (%s, 'assistant', %s)",
        [id, text],
    )
