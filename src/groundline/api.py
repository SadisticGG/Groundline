"""HTTP API."""

import hmac
import json
import logging
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Annotated, NoReturn, cast
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from openai import OpenAIError
from pydantic import AfterValidator, BaseModel, Field

from groundline import __version__
from groundline.actions import Action, Actions, Event, customer_text
from groundline.actions import Status as ActionStatus
from groundline.agent import Agent
from groundline.answers import Answer, Answerer
from groundline.config import Settings
from groundline.conversations import Conversation, Conversations, Message
from groundline.db import Pool, create_pool, migrate
from groundline.documents import Document, Documents
from groundline.embeddings import Embedder, create_embedder
from groundline.extract import KINDS, kind_of
from groundline.models import AnswerModel, ToolChat, create_model, create_tool_chat
from groundline.search import Passage, Search
from groundline.tools import Policy, Toolbox, create_toolbox
from groundline.verification import Verifier, create_verifier

log = logging.getLogger("groundline.api")

_MODEL_ERROR = "The language model is unavailable. Please try again."
_MULTIPART_OVERHEAD = 64 * 1024


@dataclass(frozen=True, slots=True)
class Services:
    pool: Pool
    documents: Documents
    search: Search
    answerer: Answerer
    conversations: Conversations
    actions: Actions
    # None when the service runs without a language model.
    agent: Agent | None
    policies: dict[str, Policy]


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
    agent = None
    if chat:
        agent = Agent(search, chat, actions, toolbox, verifier, passages=settings.search_limit)
    return Services(
        pool=pool,
        documents=Documents(pool),
        search=search,
        answerer=answerer,
        conversations=Conversations(pool),
        actions=actions,
        agent=agent,
        policies=toolbox.policies if toolbox else {},
    )


def _services(request: Request) -> Services:
    return cast(Services, request.app.state.services)


Use = Annotated[Services, Depends(_services)]


Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))]


def _question(text: str) -> str:
    text = text.replace("\0", "").strip()  # PostgreSQL text cannot hold NUL
    if not text:
        raise ValueError("must not be blank")
    return text


Question = Annotated[str, Field(max_length=2000), AfterValidator(_question)]


class SearchRequest(BaseModel):
    query: Question
    limit: int = Field(default=6, ge=1, le=50)


def _name(text: str) -> str:
    text = text.strip()
    if not text or not text.isprintable():
        raise ValueError("must be printable and not blank")
    return text


Name = Annotated[str, Field(max_length=100), AfterValidator(_name)]


class NewConversation(BaseModel):
    # Who the customer is according to *your* sign-in. Leave it out for a
    # visitor: without it the assistant sees no orders and proposes nothing.
    customer_id: Name | None = None


class NewMessage(BaseModel):
    text: Question


class ConversationView(Conversation):
    messages: list[Message]


class ReplyView(Answer):
    action_id: UUID | None = None


class Decision(BaseModel):
    approve: bool
    # Who decided, for the log. The token proves the role, not the person.
    operator: Name
    note: str = Field(default="", max_length=1000)


class Retry(BaseModel):
    operator: Name


class ActionView(Action):
    events: list[Event]


class AskRequest(BaseModel):
    question: Question
    stream: bool = False


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()  # type: ignore[call-arg]  # filled from the environment
    token = settings.api_token.get_secret_value().encode()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with create_pool(settings.database_url.get_secret_value()) as pool:
            await migrate(pool)
            app.state.services = create_services(
                settings,
                pool,
                create_embedder(settings),
                create_model(settings),
                verifier=create_verifier(settings),
                chat=create_tool_chat(settings),
                toolbox=create_toolbox(settings),
            )
            yield

    def authenticate(
        given: Credentials,
    ) -> None:
        if given is None or not hmac.compare_digest(given.credentials.encode(), token):
            raise HTTPException(401, "Invalid API token.", {"WWW-Authenticate": "Bearer"})

    operator_token = settings.operator_token

    def authenticate_operator(
        given: Credentials,
    ) -> None:
        if operator_token is None:
            raise HTTPException(404, "Actions are not set up.")
        expected = operator_token.get_secret_value().encode()
        if given is None or not hmac.compare_digest(given.credentials.encode(), expected):
            raise HTTPException(401, "Invalid operator token.", {"WWW-Authenticate": "Bearer"})

    app = FastAPI(
        title="Groundline",
        version=__version__,
        lifespan=lifespan,
        max_body_size=settings.max_upload_bytes + _MULTIPART_OVERHEAD,
    )
    guarded = [Depends(authenticate)]
    for_operators = [Depends(authenticate_operator)]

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
    async def open_conversation(use: Use, body: NewConversation) -> Conversation:
        return await use.conversations.create(body.customer_id)

    @app.get("/v1/conversations/{id}", dependencies=guarded, tags=["conversations"])
    async def get_conversation(use: Use, id: UUID) -> ConversationView:
        conversation = await use.conversations.get(id)
        if conversation is None:
            raise HTTPException(404, "No such conversation.")
        messages = await use.conversations.messages(id)
        return ConversationView(**conversation.model_dump(), messages=messages)

    @app.post("/v1/conversations/{id}/messages", dependencies=guarded, tags=["conversations"])
    async def send_message(use: Use, id: UUID, body: NewMessage) -> ReplyView:
        """The assistant's reply. `action_id` is set when a request now waits for an operator."""
        if use.agent is None:
            raise HTTPException(501, "Conversations need a language model; use /v1/ask.")
        conversation = await use.conversations.get(id)
        if conversation is None:
            raise HTTPException(404, "No such conversation.")
        if not await use.conversations.begin(id):
            raise HTTPException(409, "The previous message is still being answered.")
        try:
            history = await use.conversations.messages(id, last=20)
            reply = await use.agent.reply(conversation, history, body.text)
            action_id = reply.action.id if reply.action else None
            await use.conversations.add_exchange(
                id, body.text, reply.answer.text, reply.answer.citations, action_id
            )
        except OpenAIError as e:
            log.exception("model call failed")
            raise HTTPException(502, _MODEL_ERROR) from e
        finally:
            await use.conversations.end(id)
        return ReplyView(**reply.answer.model_dump(), action_id=action_id)

    @app.get("/v1/actions", dependencies=for_operators, tags=["actions"])
    async def list_actions(
        use: Use,
        status: ActionStatus | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> list[Action]:
        """Oldest first. `preview` is what the shop system said when the request was made."""
        return await use.actions.browse(status, limit)

    @app.get("/v1/actions/{id}", dependencies=for_operators, tags=["actions"])
    async def get_action(use: Use, id: UUID) -> ActionView:
        action = await use.actions.get(id)
        if action is None:
            raise HTTPException(404, "No such action.")
        return ActionView(**action.model_dump(), events=await use.actions.events(id))

    @app.post("/v1/actions/{id}/decision", dependencies=for_operators, tags=["actions"])
    async def decide(use: Use, id: UUID, body: Decision) -> Action:
        """Approve or reject. An approved action is carried out by the worker."""
        if body.approve:
            action = await use.actions.approve(id, body.operator, body.note)
        else:
            text = customer_text(use.policies, "rejected")
            action = await use.actions.reject(id, body.operator, body.note, text)
        return action or await _why_not(use, id)

    @app.post("/v1/actions/{id}/retry", dependencies=for_operators, tags=["actions"])
    async def retry_action(use: Use, id: UUID, body: Retry) -> Action:
        """Run a failed action again. It cannot take effect twice."""
        return await use.actions.retry(id, body.operator) or await _why_not(use, id)

    return app


async def _why_not(use: Services, id: UUID) -> NoReturn:
    action = await use.actions.get(id)
    if action is None:
        raise HTTPException(404, "No such action.")
    raise HTTPException(409, f"The action is {action.status}.")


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
