"""Answers waiting customer messages, whatever channel they came from."""

import logging
from datetime import UTC, datetime
from typing import get_args

from groundline.agent import Agent, Reply
from groundline.answers import Answerer, Reason
from groundline.conversations import Channel, Conversations, Turn
from groundline.telemetry import REPLIES, REPLY_WAIT, span

_OUTCOMES = ("answered", "action", *get_args(Reason.__value__), "error", "dropped")

log = logging.getLogger("groundline.responder")


class Responder:
    def __init__(
        self, conversations: Conversations, agent: Agent | None, answerer: Answerer
    ) -> None:
        self._conversations = conversations
        self._agent = agent
        # Used without a language model: documents only, no memory, no tools.
        self._answerer = answerer
        for channel in get_args(Channel.__value__):
            for outcome in _OUTCOMES:  # so that the first one is seen as an increase
                REPLIES.labels(channel, outcome)

    async def run_once(self) -> bool:
        """Answer one conversation. False if there was nothing to do."""
        turn = await self._conversations.claim()
        if turn is None:
            return False
        await self.handle(turn)
        return True

    async def handle(self, turn: Turn) -> Reply | None:
        """The reply, or None if there is none."""
        channel = turn.conversation.channel
        with span("reply", conversation=str(turn.conversation.id), channel=channel) as current:
            reply, outcome = await self._handle(turn)
            current.set_attribute("groundline.outcome", outcome)
        REPLIES.labels(channel, outcome).inc()
        if turn.asked_at and outcome not in ("error", "dropped"):
            waited = (datetime.now(UTC) - turn.asked_at).total_seconds()
            REPLY_WAIT.labels(channel).observe(max(waited, 0))
        return reply

    async def _handle(self, turn: Turn) -> tuple[Reply | None, str]:
        id = turn.conversation.id
        try:
            reply = await self._reply(turn)
        except Exception:
            log.exception("no reply for %s, failure %d", id, turn.failures + 1)
            await self._conversations.answer_failed(turn)
            return None, "error"
        action_id = reply.action.id if reply.action else None
        answer = reply.answer
        if not await self._conversations.answer(turn, answer.text, answer.citations, action_id):
            log.info("reply for %s dropped: no longer the assistant's turn", id)
            return reply, "dropped"
        return reply, answer.reason or ("action" if reply.action else "answered")

    async def _reply(self, turn: Turn) -> Reply:
        if self._agent:
            return await self._agent.reply(turn.conversation, turn.history, turn.question)
        return Reply(await self._answerer.answer(turn.question))
