"""The whole service in one process: HTTP client, database, and the worker's steps by hand."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx

from groundline.api import create_app
from groundline.config import Settings
from groundline.db import Pool
from groundline.embeddings import OfflineEmbedder
from groundline.models import Finish, OfflineModel, ToolCall, Turn
from groundline.services import Services, create_services
from groundline.tools import Toolbox

PASSWORD = "correct horse battery"
CONSOLE = {"X-Groundline": "console"}


class ScriptedChat:
    """Says what it is told to and remembers what it was shown."""

    def __init__(self, *turns: str | Exception | list[tuple[str, dict[str, Any]]]) -> None:
        self.turns = list(turns)
        self.seen: list[list[dict[str, Any]]] = []
        self.tools: list[dict[str, Any]] = []

    async def turn(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Turn:
        self.seen.append(json.loads(json.dumps(messages)))
        self.tools = tools
        now = self.turns.pop(0) if len(self.turns) > 1 else self.turns[0]
        if isinstance(now, Exception):
            raise now
        if isinstance(now, str):
            return Turn(now, [], Finish())
        return Turn("", [ToolCall(n, json.dumps(a)) for n, a in now], Finish())


def with_services(client: httpx.AsyncClient) -> Services:
    services: Services = client.services  # type: ignore[attr-defined]
    return services


@asynccontextmanager
async def service(
    settings: Settings, pool: Pool, toolbox: Toolbox | None = None, chat: Any = None
) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(settings)
    app.state.services = create_services(
        settings, pool, OfflineEmbedder(), OfflineModel(), chat=chat, toolbox=toolbox
    )
    token = settings.api_token.get_secret_value()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app),
        base_url="https://test",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        client.services = app.state.services  # type: ignore[attr-defined]
        yield client


async def start(client: httpx.AsyncClient, customer: str | None = "anna") -> str:
    made = await client.post("/v1/conversations", json={"customer_id": customer})
    assert made.status_code == 201
    return str(made.json()["id"])


async def say(client: httpx.AsyncClient, conversation: str, text: str) -> dict[str, Any]:
    """Write as the customer and let the assistant answer."""
    got = await client.post(f"/v1/conversations/{conversation}/messages", json={"text": text})
    assert got.status_code == 202, got.text
    services = with_services(client)
    turn = await services.conversations.claim()
    assert turn
    reply = await services.responder.handle(turn)
    assert reply
    return reply.answer.model_dump(mode="json") | {
        "action_id": str(reply.action.id) if reply.action else None
    }


async def sign_in(client: httpx.AsyncClient, login: str = "olga", role: Any = "approver") -> None:
    await with_services(client).operators.add(login, login.title(), role, PASSWORD)
    body = {"login": login, "password": PASSWORD}
    got = await client.post("/v1/console/session", json=body, headers=CONSOLE)
    assert got.status_code == 200, got.text


async def operator(
    client: httpx.AsyncClient, method: str, path: str, **body: Any
) -> httpx.Response:
    if not client.cookies:
        await sign_in(client)
    return await client.request(
        method, f"/v1/console{path}", headers=CONSOLE, json=body if method == "POST" else None
    )
