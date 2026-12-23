"""Whole conversations: the assistant, its tools and the shop."""

import re
import tempfile
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Literal

import yaml
from mcp import Client
from pydantic import BaseModel, ConfigDict

from demo.shop.server import Shop, create_server
from evals.run import HERE, Models
from groundline.actions import Action, Actions
from groundline.agent import Agent
from groundline.answers import Answer
from groundline.config import Settings
from groundline.conversations import Conversations
from groundline.db import Pool
from groundline.search import Search
from groundline.tools import Toolbox, load_policies

# Tool results are part of what is recorded, so the shop's calendar stands still.
TODAY = date(2026, 6, 15)


class Scenario(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    split: Literal["dev", "test"]
    say: list[str]
    action: tuple[str, str] | None = None
    called: list[str] = []
    expect: list[str] = []
    reject: list[str] = []


@dataclass(slots=True)
class Played:
    scenario: Scenario
    answer: Answer
    called: list[str]
    actions: list[Action]
    checks: dict[str, bool]


def load_scenarios() -> list[Scenario]:
    raw = yaml.safe_load((HERE / "scenarios.yaml").read_text("utf-8"))
    return [Scenario.model_validate(s) for s in raw]


async def play(
    pool: Pool, scenarios: list[Scenario], models: Models, settings: Settings
) -> list[Played]:
    search = Search(
        pool,
        models.embedder,
        candidates=settings.search_candidates,
        min_similarity=settings.min_similarity,
    )
    # See run(): all embeddings first.
    await models.embedder.embed(
        ["\n".join(s.say[max(0, i - 1) : i + 1]) for s in scenarios for i in range(len(s.say))]
    )
    policies = load_policies(HERE.parent / "demo" / "tools.toml")
    played = []
    for s in scenarios:
        with tempfile.TemporaryDirectory() as folder:
            server = create_server(Shop(Path(folder) / "shop.db", lambda: TODAY))
            toolbox = Toolbox(lambda server=server: Client(server), policies)  # type: ignore[misc]
            played.append(await _play(pool, s, models, settings, search, toolbox))
        async with pool.connection() as conn:  # the next scenario starts without open requests
            await conn.execute("UPDATE actions SET status = 'rejected'")
    return played


async def _play(
    pool: Pool, s: Scenario, models: Models, settings: Settings, search: Search, toolbox: Toolbox
) -> Played:
    conversations, actions = Conversations(pool), Actions(pool)
    agent = Agent(
        search,
        models.tool_chat,
        actions,
        toolbox,
        models.verifier,
        passages=settings.search_limit,
    )
    id, _ = await conversations.create("anna")
    called: list[str] = []
    for text in s.say:
        await conversations.receive(id, text)
        turn = await conversations.claim()
        assert turn  # noqa: S101  # it was received a moment ago
        reply = await agent.reply(turn.conversation, turn.history, turn.question)
        called += reply.called
        await conversations.answer(turn, reply.answer.text, reply.answer.citations, None)
    waiting = [a for a in await actions.browse("pending", 50)]
    answer = reply.answer
    text = re.sub(r"\[\d+\]", "", answer.text).replace("*", "")
    wanted = [s.action] if s.action else []
    got = [(a.tool, str(a.arguments.get("order_id")).strip().upper()) for a in waiting]
    checks = {
        "right_action": got == wanted,
        "handled": got == wanted
        and all(c in called for c in s.called)
        and answer.answered >= bool(s.expect)
        and all(re.search(p, text, re.IGNORECASE) for p in s.expect)
        and not any(re.search(p, text, re.IGNORECASE) for p in s.reject),
    }
    return Played(s, answer, called, waiting, checks)
