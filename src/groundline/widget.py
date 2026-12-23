"""What the chat widget on a website talks to.

A browser proves itself with the token of one conversation. Visitors open
their own; for a signed-in customer the site's backend opens it with
POST /v1/conversations and hands over the token, so nobody can claim to be
somebody else from the browser.
"""

from datetime import datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from groundline.config import Settings
from groundline.conversations import Message, State
from groundline.limits import network
from groundline.services import Key, Services, Text, Use, Version, Wait

_BUSY = "Too many messages. Please wait a little."
_FULL = "The assistant has reached its limit for today."


class Opened(BaseModel):
    token: str


class Source(BaseModel):
    number: int
    kind: Literal["document", "tool"]
    title: str
    heading: str
    quote: str


class WidgetMessage(BaseModel):
    id: int
    role: Literal["customer", "assistant", "operator"]
    author: str | None
    text: str
    sources: list[Source]
    created_at: datetime


class WidgetConversation(BaseModel):
    version: str = ""
    state: State
    operator: str | None
    replying: bool
    messages: list[WidgetMessage]


class CustomerMessage(BaseModel):
    text: Text
    key: Key


class PersonRequest(BaseModel):
    language: Literal["en", "ru"] = "en"


Bearer = Annotated[HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))]


async def _conversation(use: Use, given: Bearer) -> UUID:
    id = await use.conversations.of_token(given.credentials) if given else None
    if id is None:
        raise HTTPException(401, "No such conversation.", {"WWW-Authenticate": "Bearer"})
    return id


Mine = Annotated[UUID, Depends(_conversation)]


def _view(message: Message) -> WidgetMessage:
    return WidgetMessage(
        **message.model_dump(include={"id", "role", "author", "text", "created_at"}),
        # What a tool returned is raw data of another system: only say that it was used.
        sources=[
            Source(number=c.number, kind="tool", title="", heading="", quote="")
            if c.kind == "tool"
            else Source(**c.model_dump(include={"number", "kind", "title", "heading", "quote"}))
            for c in message.citations
        ],
    )


async def _within_limits(use: Services, id: UUID, address: str) -> bool:
    return (
        await use.limits.allow(f"message:{id}", 12, timedelta(minutes=1))
        and await use.limits.allow(f"messages:{id}", 200, timedelta(days=1))
        and await use.limits.allow(f"address:{address}", 120, timedelta(hours=1))
    )


def router(settings: Settings) -> APIRouter:
    r = APIRouter(prefix="/v1/widget", tags=["widget"])

    @r.post("/conversations", status_code=201)
    async def open_conversation(use: Use, request: Request) -> Opened:
        """A conversation for a visitor who is not signed in."""
        if not settings.widget_origins:
            raise HTTPException(404, "The widget is not set up.")
        address = network(request.client.host if request.client else None)
        if not await use.limits.allow(f"open:{address}", 20, timedelta(hours=1)):
            raise HTTPException(429, _BUSY)
        _, token = await use.conversations.create(None, "web")
        return Opened(token=token)

    @r.get("/conversation")
    async def read(
        use: Use, id: Mine, version: Version = None, wait: Wait = 0
    ) -> WidgetConversation:
        async def load() -> WidgetConversation:
            conversation = await use.conversations.get(id)
            assert conversation  # noqa: S101  # conversations are never deleted
            return WidgetConversation(
                state=conversation.state,
                operator=conversation.operator,
                replying=conversation.replying,
                messages=[_view(m) for m in await use.conversations.messages(id)],
            )

        found = await use.news.newer(str(id), load, version, wait)
        if found is None:
            raise HTTPException(204)
        found[0].version = found[1]
        return found[0]

    @r.post("/messages", status_code=202)
    async def write(use: Use, id: Mine, body: CustomerMessage, request: Request) -> None:
        address = network(request.client.host if request.client else None)
        if not await _within_limits(use, id, address):
            raise HTTPException(429, _BUSY)
        if not await use.limits.allow_today(settings.daily_messages):
            raise HTTPException(503, _FULL)
        await use.conversations.receive(id, body.text, body.key)

    @r.post("/person", status_code=202)
    async def call_person(use: Use, id: Mine, body: PersonRequest) -> None:
        """Stop the assistant and ask for an operator."""
        await use.conversations.call_person(id, russian=body.language == "ru")

    return r
