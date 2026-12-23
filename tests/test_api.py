import json
from collections.abc import AsyncGenerator, AsyncIterator

import httpx
import pytest
from fastapi import FastAPI
from openai import OpenAIError

from groundline.api import create_app
from groundline.config import Settings
from groundline.db import Pool
from groundline.embeddings import OfflineEmbedder
from groundline.models import AnswerModel, Finish, OfflineModel
from groundline.search import Passage
from groundline.services import create_services
from groundline.worker import Worker
from tests.service import CONSOLE

RETURNS = b"# Returns\n\nYou can return an item within 30 days."


class BrokenModel:
    async def stream(self, question: str, passages: list[Passage]) -> AsyncGenerator[str | Finish]:
        yield "You can "
        raise OpenAIError("secret-host is down")


def app_with(settings: Settings, pool: Pool, model: AnswerModel) -> FastAPI:
    app = create_app(settings)
    app.state.services = create_services(settings, pool, OfflineEmbedder(), model)
    return app


def connect(app: FastAPI, headers: dict[str, str]) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app)
    return httpx.AsyncClient(transport=transport, base_url="http://test", headers=headers)


def bearer(settings: Settings) -> dict[str, str]:
    return {"Authorization": f"Bearer {settings.api_token.get_secret_value()}"}


@pytest.fixture
async def client(settings: Settings, pool: Pool) -> AsyncIterator[httpx.AsyncClient]:
    settings = settings.model_copy(update={"max_upload_bytes": 1000})
    async with connect(app_with(settings, pool, OfflineModel()), bearer(settings)) as c:
        yield c


def events(body: str) -> list[tuple[str, dict[str, object]]]:
    parsed = []
    for block in body.strip().split("\n\n"):
        name, data = block.split("\n")
        parsed.append((name.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return parsed


async def test_upload_ask_delete(client: httpx.AsyncClient, worker: Worker) -> None:
    up = await client.post("/v1/documents", files={"file": ("dir/returns.md", RETURNS)})
    assert up.status_code == 202 and up.json()["name"] == "returns.md"
    await worker.run_once()
    again = await client.post("/v1/documents", files={"file": ("returns.md", RETURNS)})
    assert again.status_code == 200 and again.json()["status"] == "ready"
    assert [d["title"] for d in (await client.get("/v1/documents")).json()] == ["Returns"]

    question = {"question": "How many days to return an item?"}
    answer = (await client.post("/v1/ask", json=question)).json()
    assert answer["answered"] and "30 days" in answer["text"]
    assert answer["citations"][0]["document"] == "returns.md"

    streamed = await client.post("/v1/ask", json=question | {"stream": True})
    assert streamed.headers["content-type"].startswith("text/event-stream")
    got = events(streamed.text)
    assert got[-1] == ("answer", answer)
    assert "".join(str(d["text"]) for n, d in got if n == "delta") == answer["text"]

    url = f"/v1/documents/{up.json()['id']}"
    assert (await client.delete(url)).status_code == 204
    assert (await client.get(url)).status_code == 404
    assert (await client.delete(url)).status_code == 404
    refused = (await client.post("/v1/ask", json=question)).json()
    assert (refused["answered"], refused["reason"]) == (False, "no_sources")


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer no"}, {"Authorization": "x"}])
async def test_every_v1_endpoint_needs_the_token(
    settings: Settings, pool: Pool, headers: dict[str, str]
) -> None:
    app = app_with(settings, pool, OfflineModel())
    calls = [
        (method, path.replace("{id}", "00000000-0000-0000-0000-000000000000"))
        for path, item in app.openapi()["paths"].items()
        if path.startswith("/v1")
        for method in item
    ]
    assert len(calls) == 25
    # Signing in, signing out and visitors: see test_channels.py.
    for public in (
        ("post", "/v1/console/session"),
        ("delete", "/v1/console/session"),
        ("post", "/v1/widget/conversations"),
    ):
        calls.remove(public)
    async with connect(app, headers | CONSOLE) as c:
        for method, path in calls:
            assert (await c.request(method, path)).status_code == 401, (method, path)


@pytest.mark.parametrize(
    ("name", "content", "status"),
    [
        ("run.exe", b"x", 415),
        ("x" * 250 + ".md", b"x", 422),
        ("big.md", b"x" * 1001, 413),
        ("huge.md", b"x" * 100_000, 413),
    ],
)
async def test_bad_uploads(
    client: httpx.AsyncClient, name: str, content: bytes, status: int
) -> None:
    got = await client.post("/v1/documents", files={"file": (name, content)})
    assert got.status_code == status, got.text


async def test_body_without_a_length_is_limited_too(client: httpx.AsyncClient) -> None:
    async def body() -> AsyncIterator[bytes]:
        for _ in range(100):
            yield b" " * 1000

    assert (await client.post("/v1/ask", content=body())).status_code == 413


@pytest.mark.parametrize("question", ["", " \0 ", "x" * 2001, None])
async def test_bad_questions(client: httpx.AsyncClient, question: str | None) -> None:
    assert (await client.post("/v1/ask", json={"question": question})).status_code == 422


@pytest.mark.parametrize("raw", ['{"question": "a\\u0000b"}', '{"question": "a\\ud800b"}'])
async def test_odd_characters_are_not_a_server_error(client: httpx.AsyncClient, raw: str) -> None:
    got = await client.post("/v1/ask", content=raw, headers={"Content-Type": "application/json"})
    assert got.status_code in (200, 422)


async def test_model_failure_hides_the_cause(
    settings: Settings, pool: Pool, worker: Worker
) -> None:
    async with connect(app_with(settings, pool, BrokenModel()), bearer(settings)) as c:
        await c.post("/v1/documents", files={"file": ("returns.md", RETURNS)})
        await worker.run_once()
        plain = await c.post("/v1/ask", json={"question": "return an item"})
        streamed = await c.post("/v1/ask", json={"question": "return an item", "stream": True})
    assert plain.status_code == 502
    assert [name for name, _ in events(streamed.text)] == ["delta", "error"]
    assert "secret-host" not in plain.text + streamed.text


async def test_health(client: httpx.AsyncClient) -> None:
    assert (await client.get("/healthz")).status_code == 200
    assert (await client.get("/readyz")).status_code == 200
