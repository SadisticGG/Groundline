"""The parts of the service, put together once per process."""

from dataclasses import dataclass
from typing import Annotated, cast

from fastapi import Depends, Query, Request
from pydantic import AfterValidator, Field

from groundline.actions import Actions
from groundline.agent import Agent
from groundline.answers import Answerer
from groundline.config import Settings
from groundline.conversations import Conversations
from groundline.db import Pool
from groundline.documents import Documents
from groundline.embeddings import Embedder, create_embedder
from groundline.limits import Limits
from groundline.models import AnswerModel, ToolChat, create_model, create_tool_chat
from groundline.news import News
from groundline.operators import Operators
from groundline.responder import Responder
from groundline.search import Search
from groundline.tools import Policy, Toolbox, create_toolbox
from groundline.verification import Verifier, create_verifier


@dataclass(frozen=True, slots=True)
class Services:
    pool: Pool
    documents: Documents
    search: Search
    answerer: Answerer
    conversations: Conversations
    actions: Actions
    policies: dict[str, Policy]
    responder: Responder
    operators: Operators
    limits: Limits
    news: News


def create_services(
    settings: Settings,
    pool: Pool,
    embedder: Embedder,
    model: AnswerModel,
    *,
    verifier: Verifier | None = None,
    chat: ToolChat | None = None,
    toolbox: Toolbox | None = None,
) -> Services:
    search = Search(
        pool,
        embedder,
        candidates=settings.search_candidates,
        min_similarity=settings.min_similarity,
    )
    answerer = Answerer(search, model, verifier, passages=settings.search_limit)
    actions = Actions(pool)
    conversations = Conversations(pool)
    agent = None
    if chat:
        agent = Agent(search, chat, actions, toolbox, verifier, passages=settings.search_limit)
    return Services(
        pool=pool,
        documents=Documents(pool),
        search=search,
        answerer=answerer,
        conversations=conversations,
        actions=actions,
        policies=toolbox.policies if toolbox else {},
        responder=Responder(conversations, agent, answerer),
        operators=Operators(pool),
        limits=Limits(pool),
        news=News(),
    )


def services_from(settings: Settings, pool: Pool) -> Services:
    return create_services(
        settings,
        pool,
        create_embedder(settings),
        create_model(settings),
        verifier=create_verifier(settings),
        chat=create_tool_chat(settings),
        toolbox=create_toolbox(settings),
    )


# --- what the HTTP endpoints have in common


def _services(request: Request) -> Services:
    return cast(Services, request.app.state.services)


Use = Annotated[Services, Depends(_services)]


def _text(text: str) -> str:
    text = text.replace("\0", "").strip()  # PostgreSQL text cannot hold NUL
    if not text:
        raise ValueError("must not be blank")
    return text


def _name(text: str) -> str:
    text = text.strip()
    if not text or not text.isprintable():
        raise ValueError("must be printable and not blank")
    return text


Text = Annotated[str, Field(max_length=2000), AfterValidator(_text)]
Name = Annotated[str, Field(max_length=100), AfterValidator(_name)]
Key = Annotated[str, Field(max_length=100), AfterValidator(_name)]

# Long polling: send the `version` you have and get the next one, or 204.
Version = Annotated[str | None, Query(max_length=32)]
Wait = Annotated[float, Query(ge=0, le=25)]
