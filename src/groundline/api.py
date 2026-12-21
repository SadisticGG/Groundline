"""HTTP API."""

import hmac
import json
import logging
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Annotated, cast
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from openai import OpenAIError
from pydantic import AfterValidator, BaseModel, Field

from groundline import __version__
from groundline.answers import Answer, Answerer
from groundline.config import Settings
from groundline.db import Pool, create_pool, migrate
from groundline.documents import Document, Documents
from groundline.embeddings import Embedder, create_embedder
from groundline.extract import KINDS, kind_of
from groundline.models import AnswerModel, create_model
from groundline.search import Passage, Search

log = logging.getLogger("groundline.api")

_MODEL_ERROR = "The language model is unavailable. Please try again."
_MULTIPART_OVERHEAD = 64 * 1024


@dataclass(frozen=True, slots=True)
class Services:
    pool: Pool
    documents: Documents
    search: Search
    answerer: Answerer


def create_services(
    settings: Settings, pool: Pool, embedder: Embedder, model: AnswerModel
) -> Services:
    search = Search(
        pool,
        embedder,
        candidates=settings.search_candidates,
        min_similarity=settings.min_similarity,
    )
    answerer = Answerer(search, model, passages=settings.search_limit)
    return Services(pool, Documents(pool), search, answerer)


def _services(request: Request) -> Services:
    return cast(Services, request.app.state.services)


Use = Annotated[Services, Depends(_services)]


def _question(text: str) -> str:
    text = text.replace("\0", "").strip()  # PostgreSQL text cannot hold NUL
    if not text:
        raise ValueError("must not be blank")
    return text


Question = Annotated[str, Field(max_length=2000), AfterValidator(_question)]


class SearchRequest(BaseModel):
    query: Question
    limit: int = Field(default=6, ge=1, le=50)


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
                settings, pool, create_embedder(settings), create_model(settings)
            )
            yield

    def authenticate(
        given: Annotated[
            HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))
        ],
    ) -> None:
        if given is None or not hmac.compare_digest(given.credentials.encode(), token):
            raise HTTPException(401, "Invalid API token.", {"WWW-Authenticate": "Bearer"})

    app = FastAPI(
        title="Groundline",
        version=__version__,
        lifespan=lifespan,
        max_body_size=settings.max_upload_bytes + _MULTIPART_OVERHEAD,
    )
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
