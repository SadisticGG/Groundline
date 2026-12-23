"""Answers waiting customer messages, whatever channel they came from."""

import logging

from groundline.agent import Agent, Reply
from groundline.answers import Answerer
from groundline.conversations import Conversations, Turn

log = logging.getLogger("groundline.responder")


class Responder:
    def __init__(
        self, conversations: Conversations, agent: Agent | None, answerer: Answerer
    ) -> None:
        self._conversations = conversations
        self._agent = agent
        # Used without a language model: documents only, no memory, no tools.
        self._answerer = answerer

    async def run_once(self) -> bool:
        """Answer one conversation. False if there was nothing to do."""
        turn = await self._conversations.claim()
        if turn is None:
            return False
        await self.handle(turn)
        return True

    async def handle(self, turn: Turn) -> Reply | None:
        """The reply, or None if there is none."""
        id = turn.conversation.id
        try:
            reply = await self._reply(turn)
        except Exception:
            log.exception("no reply for %s, failure %d", id, turn.failures + 1)
            await self._conversations.answer_failed(turn)
            return None
        action_id = reply.action.id if reply.action else None
        answer = reply.answer
        if not await self._conversations.answer(turn, answer.text, answer.citations, action_id):
            log.info("reply for %s dropped: no longer the assistant's turn", id)
        return reply

    async def _reply(self, turn: Turn) -> Reply:
        if self._agent:
            return await self._agent.reply(turn.conversation, turn.history, turn.question)
        return Reply(await self._answerer.answer(turn.question))
