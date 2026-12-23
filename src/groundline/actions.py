"""Actions that wait for a human, and the log of what became of them.

The assistant can only propose. An operator approves or rejects, a worker
carries out, and every step is written to `action_events` in the transaction
that makes it. The action's id is the idempotency key of the tool call, so a
call repeated after a lost reply cannot take effect twice.
"""

import json
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import DictRow, class_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from groundline.answers import is_russian
from groundline.db import Pool
from groundline.telemetry import span
from groundline.tools import Moment, Policy, Toolbox, ToolRefused

log = logging.getLogger("groundline.actions")

MAX_ATTEMPTS = 5
LEASE = timedelta(minutes=2)

type Status = Literal["pending", "approved", "rejected", "running", "done", "failed", "unknown"]


class Action(BaseModel):
    id: UUID
    conversation_id: UUID
    customer_id: str
    tool: str
    arguments: dict[str, Any]
    preview: dict[str, Any] | None
    status: Status
    result: dict[str, Any] | None
    error: str | None
    attempts: int
    created_at: datetime
    updated_at: datetime


class Event(BaseModel):
    at: datetime
    event: str
    actor: str
    detail: dict[str, Any]


_COLUMNS = (
    "id, conversation_id, customer_id, tool, arguments, preview, status, result, error,"
    " attempts, created_at, updated_at"
)


class Actions:
    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    async def propose(
        self,
        conversation_id: UUID,
        customer_id: str,
        tool: str,
        arguments: dict[str, Any],
        preview: dict[str, Any] | None,
        subject: list[str],
    ) -> tuple[Action, bool]:
        """Queue for approval. An open request about the same subject is returned instead."""
        about = {k: str(arguments.get(k)).strip().upper() for k in subject or arguments}
        key = json.dumps(about, sort_keys=True, ensure_ascii=False)
        while True:
            async with self._pool.connection() as conn, conn.transaction():
                cur = conn.cursor(row_factory=class_row(Action))
                await cur.execute(
                    f"""
                    INSERT INTO actions
                        (conversation_id, customer_id, tool, arguments, preview, subject)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (customer_id, tool, subject)
                        WHERE status IN ('pending', 'approved', 'running', 'unknown')
                        DO NOTHING
                    RETURNING {_COLUMNS}
                    """,  # noqa: S608  # constant column list
                    [
                        conversation_id,
                        customer_id,
                        tool,
                        Jsonb(arguments),
                        None if preview is None else Jsonb(preview),
                        key,
                    ],
                )
                if created := await cur.fetchone():
                    await _record(conn, created.id, "proposed", "assistant", arguments)
                    return created, True
                await cur.execute(
                    f"""
                    SELECT {_COLUMNS} FROM actions
                    WHERE customer_id = %s AND tool = %s AND subject = %s
                      AND status IN ('pending', 'approved', 'running', 'unknown')
                    """,  # noqa: S608
                    [customer_id, tool, key],
                )
                if existing := await cur.fetchone():
                    return existing, False
            # The open request was closed between the two statements: try again.

    async def browse(
        self, status: Status | None, limit: int, *, conversation_id: UUID | None = None
    ) -> list[Action]:
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=class_row(Action))
            await cur.execute(
                f"SELECT {_COLUMNS} FROM actions"  # noqa: S608
                " WHERE (%(status)s::text IS NULL OR status = %(status)s)"
                " AND (%(conversation)s::uuid IS NULL OR conversation_id = %(conversation)s)"
                " ORDER BY created_at, id LIMIT %(limit)s",
                {"status": status, "conversation": conversation_id, "limit": limit},
            )
            return await cur.fetchall()

    async def get(self, id: UUID) -> Action | None:
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=class_row(Action))
            await cur.execute(f"SELECT {_COLUMNS} FROM actions WHERE id = %s", [id])  # noqa: S608
            return await cur.fetchone()

    async def events(self, id: UUID) -> list[Event]:
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=class_row(Event))
            await cur.execute(
                "SELECT at, event, actor, detail FROM action_events"
                " WHERE action_id = %s ORDER BY id",
                [id],
            )
            return await cur.fetchall()

    async def approve(self, id: UUID, operator: str, note: str) -> Action | None:
        """None if the action is not waiting for a decision (any more)."""
        return await self._move(
            id, ["pending"], "approved", "approved", f"operator:{operator}", {"note": note}
        )

    async def reject(
        self, id: UUID, operator: str, note: str, text: Callable[[Action, bool], str]
    ) -> Action | None:
        return await self._move(
            id, ["pending"], "rejected", "rejected", f"operator:{operator}", {"note": note}, text
        )

    async def retry(self, id: UUID, operator: str) -> Action | None:
        """Run an action again that failed or whose outcome is unknown. The key stays the same."""
        return await self._move(
            id, ["failed", "unknown"], "approved", "retried", f"operator:{operator}", {}
        )

    async def claim(self) -> Action | None:
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=class_row(Action))
            await cur.execute(
                f"""
                UPDATE actions
                SET status = 'running', attempts = attempts + 1, run_after = now() + %s,
                    updated_at = now()
                WHERE id = (
                    SELECT id FROM actions
                    WHERE status IN ('approved', 'running') AND run_after <= now()
                    ORDER BY run_after FOR UPDATE SKIP LOCKED LIMIT 1)
                RETURNING {_COLUMNS}
                """,  # noqa: S608
                [LEASE],
            )
            return await cur.fetchone()

    async def finish(
        self,
        action: Action,
        status: Literal["done", "failed", "unknown", "approved"],
        *,
        text: Callable[[Action, bool], str] | None = None,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        retry_in: timedelta = timedelta(0),
    ) -> Action | None:
        """Record the outcome of the attempt `action`. None if it is not ours any more."""
        event = "attempt failed" if status == "approved" else status
        detail = {"attempt": action.attempts} | ({"error": error} if error else {}) | (result or {})
        return await self._move(
            action.id,
            ["running"],
            status,
            event,
            "worker",
            detail,
            text,
            attempts=action.attempts,
            result=result,
            error=error,
            retry_in=retry_in,
        )

    async def _move(
        self,
        id: UUID,
        allowed: list[str],
        status: Status,
        event: str,
        actor: str,
        detail: dict[str, Any],
        text: Callable[[Action, bool], str] | None = None,
        *,
        attempts: int | None = None,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        retry_in: timedelta = timedelta(0),
    ) -> Action | None:
        """Change the state, log it and tell the customer, all or nothing."""
        async with self._pool.connection() as conn, conn.transaction():
            cur = conn.cursor(row_factory=class_row(Action))
            await cur.execute(
                f"""
                UPDATE actions
                SET status = %(status)s, result = %(result)s, error = %(error)s,
                    run_after = now() + %(retry_in)s, updated_at = now(),
                    attempts = CASE WHEN %(event)s = 'retried' THEN 0 ELSE attempts END
                WHERE id = %(id)s AND status = ANY(%(allowed)s)
                  AND (%(attempts)s::int IS NULL OR attempts = %(attempts)s)
                RETURNING {_COLUMNS}
                """,  # noqa: S608
                {
                    "id": id,
                    "allowed": allowed,
                    "status": status,
                    "event": event,
                    "attempts": attempts,
                    "result": None if result is None else Jsonb(result),
                    "error": error,
                    "retry_in": retry_in,
                },
            )
            action = await cur.fetchone()
            if action is None:
                return None
            await _record(conn, id, event, actor, detail)
            if text:
                last = await (
                    await conn.execute(
                        "SELECT text FROM messages WHERE conversation_id = %s"
                        " AND role = 'customer' ORDER BY id DESC LIMIT 1",
                        [action.conversation_id],
                    )
                ).fetchone()
                await conn.execute(
                    "INSERT INTO messages (conversation_id, role, text, action_id)"
                    " VALUES (%s, 'assistant', %s, %s)",
                    [
                        action.conversation_id,
                        text(action, last is not None and is_russian(last["text"])),
                        id,
                    ],
                )
            return action


async def _record(
    conn: AsyncConnection[DictRow], id: UUID, event: str, actor: str, detail: dict[str, Any]
) -> None:
    await conn.execute(
        "INSERT INTO action_events (action_id, event, actor, detail) VALUES (%s, %s, %s, %s)",
        [id, event, actor, Jsonb(detail)],
    )


def customer_text(policies: dict[str, Policy], moment: Moment) -> Callable[[Action, bool], str]:
    """What the customer reads when an action reaches `moment`: written by code."""

    def text(action: Action, russian: bool) -> str:
        policy = policies.get(action.tool) or Policy(policy="approve")
        values = action.arguments | (action.result or {})
        return policy.message(moment, "ru" if russian else "en", values)

    return text


class ActionRunner:
    """Carries out approved actions."""

    def __init__(self, actions: Actions, toolbox: Toolbox) -> None:
        self._actions = actions
        self._toolbox = toolbox

    async def run_once(self) -> bool:
        action = await self._actions.claim()
        if action is None:
            return False
        policies = self._toolbox.policies
        if action.attempts > MAX_ATTEMPTS:  # it kept killing the worker
            await self._actions.finish(
                action, "unknown", error="Interrupted too many times; check the shop system."
            )
            return True
        try:
            spec = (await self._toolbox.specs()).get(action.tool)
            if spec is None or policies[action.tool].policy != "approve":
                raise ToolRefused("The tool is no longer offered.")
            with span("action", action=str(action.id), attempt=action.attempts):
                result = await self._toolbox.call(
                    spec, action.arguments, customer_id=action.customer_id, key=str(action.id)
                )
        except ToolRefused as e:
            log.info("action %s refused: %s", action.id, e)
            await self._actions.finish(
                action, "failed", error=str(e), text=customer_text(policies, "failed")
            )
        except Exception:
            # No reply is not a "no": the tool may have done it. Ask again with
            # the same key, and leave the last word to a human.
            log.exception("action %s: no answer, attempt %d", action.id, action.attempts)
            if action.attempts < MAX_ATTEMPTS:
                await self._actions.finish(
                    action,
                    "approved",
                    error="The shop system did not answer.",
                    retry_in=timedelta(seconds=2 * 4 ** (action.attempts - 1)),
                )
            else:
                await self._actions.finish(
                    action, "unknown", error="The shop system did not answer; check it there."
                )
        else:
            log.info("action %s done", action.id)
            await self._actions.finish(
                action, "done", result=result, text=customer_text(policies, "done")
            )
        return True
