"""HTTP API."""

import asyncio
import hmac
import json
import logging
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing, asynccontextmanager
from pathlib import PurePosixPath
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from openai import OpenAIError
from pydantic import BaseModel, Field

from groundline import __version__, console, widget
from groundline.answers import Answer, Answerer
from groundline.config import Settings
from groundline.conversations import Conversation, Message
from groundline.db import create_pool, migrate
from groundline.documents import Document
from groundline.extract import KINDS, kind_of
from groundline.search import Passage
from groundline.services import Key, Name, Text, Use, Version, Wait, services_from
from groundline.telegram import create_link
from groundline.telemetry import CountRequests, start_telemetry
from groundline.web import mount_web

log = logging.getLogger("groundline.api")

_MODEL_ERROR = "The language model is unavailable. Please try again."
_MULTIPART_OVERHEAD = 64 * 1024


Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))]


class SearchRequest(BaseModel):
    query: Text
    limit: int = Field(default=6, ge=1, le=50)


class NewConversation(BaseModel):
    # Who the customer is according to *your* sign-in. Leave it out for a
    # visitor: without it the assistant sees no orders and proposes nothing.
    customer_id: Name | None = None


class NewMessage(BaseModel):
    text: Text
    # The same message sent twice with one key is stored once.
    key: Key | None = None


class ConversationView(Conversation):
    version: str = ""
    messages: list[Message]


class OpenedConversation(BaseModel):
    id: UUID
    # Give it to the widget of this customer; it opens this conversation only.
    token: str


class NewTelegramLink(BaseModel):
    customer_id: Name


class TelegramLink(BaseModel):
    # For https://t.me/<your bot>?start=<code>. Works once, for 15 minutes.
    code: str


class AskRequest(BaseModel):
    question: Text
    stream: bool = False


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()  # type: ignore[call-arg]  # filled from the environment
    token = settings.api_token.get_secret_value().encode()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        start_telemetry(settings, "api")
        async with create_pool(settings.database_url.get_secret_value()) as pool:
            await migrate(pool)
            app.state.services = services_from(settings, pool)
            url = settings.database_url.get_secret_value()
            listening = asyncio.create_task(app.state.services.news.listen(url))
            yield
            listening.cancel()

    def authenticate(
        given: Credentials,
    ) -> None:
        if given is None or not hmac.compare_digest(given.credentials.encode(), token):
            raise HTTPException(401, "Invalid API token.", {"WWW-Authenticate": "Bearer"})

    app = FastAPI(
        title="Groundline",
        version=__version__,
        lifespan=lifespan,
        max_body_size=settings.max_upload_bytes + _MULTIPART_OVERHEAD,
    )
    app.add_middleware(CountRequests)
    guarded = [Depends(authenticate)]

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, e: RequestValidationError) -> JSONResponse:
        # The stock handler echoes the input and crashes on broken Unicode in it.
        errors = [{k: error[k] for k in ("type", "loc", "msg")} for error in e.errors()]
        return JSONResponse({"detail": errors}, 422)

    @app.get("/healthz", tags=["health"])
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", tags=["health"])
    async def readyz(use: Use, response: Response) -> dict[str, str]:
        try:
            async with use.pool.connection(timeout=2) as conn:
                await conn.execute("SELECT 1")
        except Exception:
            log.exception("database is unreachable")
            response.status_code = 503
            return {"status": "unavailable"}
        return {"status": "ok"}

    @app.post("/v1/documents", status_code=202, dependencies=guarded, tags=["documents"])
    async def upload(use: Use, file: UploadFile, response: Response) -> Document:
        """Add a document, or replace the one with the same file name.

        202: queued for indexing. 200: these very bytes are here already.
        """
        name = PurePosixPath((file.filename or "").replace("\\", "/")).name
        if not name or len(name) > 200 or not name.isprintable():
            raise HTTPException(422, "The file name is missing, too long or not printable.")
        kind = kind_of(name)
        if kind is None:
            raise HTTPException(415, f"Unsupported file type. Supported: {', '.join(KINDS)}.")
        content = await file.read(settings.max_upload_bytes + 1)
        if len(content) > settings.max_upload_bytes:
            raise HTTPException(413, f"The file is larger than {settings.max_upload_bytes} bytes.")
        document, changed = await use.documents.put(name, kind, content)
        if not changed:
            response.status_code = 200
        return document

    @app.get("/v1/documents", dependencies=guarded, tags=["documents"])
    async def list_documents(
        use: Use,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
    ) -> list[Document]:
        return await use.documents.browse(limit, offset)

    @app.get("/v1/documents/{id}", dependencies=guarded, tags=["documents"])
    async def get_document(use: Use, id: UUID) -> Document:
        document = await use.documents.get(id)
        if document is None:
            raise HTTPException(404, "No such document.")
        return document

    @app.delete("/v1/documents/{id}", status_code=204, dependencies=guarded, tags=["documents"])
    async def delete_document(use: Use, id: UUID) -> None:
        if not await use.documents.delete(id):
            raise HTTPException(404, "No such document.")

    @app.post("/v1/search", dependencies=guarded, tags=["answers"])
    async def search(use: Use, body: SearchRequest) -> list[Passage]:
        """The passages an answer would be based on, best first."""
        return await use.search.find(body.query, body.limit)

    @app.post("/v1/ask", dependencies=guarded, tags=["answers"], response_model=Answer)
    async def ask(use: Use, body: AskRequest) -> Answer | StreamingResponse:
        """Answer from the documents.

        With `stream` the reply is server-sent events: `delta` with pieces of
        text, then one `answer` that replaces them, or `error`.
        """
        if body.stream:
            return StreamingResponse(
                _events(use.answerer, body.question),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        try:
            return await use.answerer.answer(body.question)
        except OpenAIError as e:
            log.exception("model call failed")
            raise HTTPException(502, _MODEL_ERROR) from e

    @app.post("/v1/conversations", status_code=201, dependencies=guarded, tags=["conversations"])
    async def open_conversation(use: Use, body: NewConversation) -> OpenedConversation:
        id, token = await use.conversations.create(body.customer_id, "api")
        return OpenedConversation(id=id, token=token)

    @app.get("/v1/conversations/{id}", dependencies=guarded, tags=["conversations"])
    async def get_conversation(
        use: Use, id: UUID, version: Version = None, wait: Wait = 0
    ) -> ConversationView:
        """With `version` and `wait`, waits for news and answers 204 if there is none."""

        async def load() -> ConversationView:
            conversation = await use.conversations.get(id)
            if conversation is None:
                raise HTTPException(404, "No such conversation.")
            messages = await use.conversations.messages(id)
            return ConversationView(**conversation.model_dump(), messages=messages)

        found = await use.news.newer(str(id), load, version, wait)
        if found is None:
            raise HTTPException(204)
        found[0].version = found[1]
        return found[0]

    @app.post(
        "/v1/conversations/{id}/messages",
        status_code=202,
        dependencies=guarded,
        tags=["conversations"],
    )
    async def send_message(use: Use, id: UUID, body: NewMessage) -> None:
        """Pass on what the customer wrote. The reply appears in the conversation."""
        if await use.conversations.get(id) is None:
            raise HTTPException(404, "No such conversation.")
        await use.conversations.receive(id, body.text, body.key)

    @app.post("/v1/telegram-links", status_code=201, dependencies=guarded, tags=["conversations"])
    async def link_telegram(use: Use, body: NewTelegramLink) -> TelegramLink:
        """Let a signed-in customer continue in Telegram as themselves."""
        return TelegramLink(code=await create_link(use.pool, body.customer_id))

    if origins := [o.strip() for o in settings.widget_origins.split(",") if o.strip()]:
        # No credentials: the console's cookie is never sent from another site.
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_methods=["GET", "POST"],
            allow_headers=["Authorization", "Content-Type"],
            max_age=3600,
        )
    app.include_router(widget.router(settings))
    app.include_router(console.router(settings))
    if settings.web_dir:
        mount_web(app, settings.web_dir)
    return app


async def _events(answerer: Answerer, question: str) -> AsyncGenerator[str]:
    try:
        async with aclosing(answerer.stream(question)) as events:
            async for event in events:
                name = "answer" if isinstance(event, Answer) else "delta"
                yield f"event: {name}\ndata: {event.model_dump_json()}\n\n"
    except Exception:
        # The status line is long gone, so the error has to be an event.
        log.exception("answer stream failed")
        yield f"event: error\ndata: {json.dumps({'detail': _MODEL_ERROR})}\n\n"
