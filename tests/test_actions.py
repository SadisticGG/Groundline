"""The assistant, the shop behind a real MCP connection, approval and execution."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import psycopg
import pytest
from mcp import Client
from pydantic import SecretStr

from demo.shop.server import Shop, create_server
from groundline.actions import MAX_ATTEMPTS, ActionRunner, Actions
from groundline.api import create_app, create_services
from groundline.config import Settings
from groundline.db import Pool
from groundline.embeddings import OfflineEmbedder
from groundline.models import Finish, OfflineModel, ToolCall, Turn
from groundline.tools import (
    Policy,
    Toolbox,
    ToolRefused,
    check_arguments,
    load_policies,
)
from groundline.worker import Worker

POLICIES = load_policies(Path(__file__).parents[1] / "demo" / "tools.toml")
OPERATOR = "operator-token-0123"


class ScriptedChat:
    """Says what it is told to and remembers what it was shown."""

    def __init__(self, *turns: str | list[tuple[str, dict[str, Any]]]) -> None:
        self.turns = list(turns)
        self.seen: list[list[dict[str, Any]]] = []
        self.tools: list[dict[str, Any]] = []

    async def turn(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Turn:
        self.seen.append(json.loads(json.dumps(messages)))
        self.tools = tools
        now = self.turns.pop(0) if len(self.turns) > 1 else self.turns[0]
        if isinstance(now, str):
            return Turn(now, [], Finish())
        return Turn("", [ToolCall(n, json.dumps(a)) for n, a in now], Finish())


@pytest.fixture
def shop(tmp_path: Path) -> Shop:
    return Shop(tmp_path / "shop.db", lambda: date(2026, 6, 15))


@pytest.fixture
def toolbox(shop: Shop) -> Toolbox:
    server = create_server(shop)
    return Toolbox(lambda: Client(server), POLICIES)


@pytest.fixture
def runner(pool: Pool, toolbox: Toolbox) -> ActionRunner:
    return ActionRunner(Actions(pool), toolbox)


@asynccontextmanager
async def service(
    settings: Settings, pool: Pool, toolbox: Toolbox | None, chat: ScriptedChat
) -> AsyncIterator[httpx.AsyncClient]:
    settings = settings.model_copy(update={"operator_token": SecretStr(OPERATOR)})
    app = create_app(settings)
    app.state.services = create_services(
        settings, pool, OfflineEmbedder(), OfflineModel(), chat=chat, toolbox=toolbox
    )
    token = settings.api_token.get_secret_value()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app),
        base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        yield client


async def start(client: httpx.AsyncClient, customer: str | None = "anna") -> str:
    made = await client.post("/v1/conversations", json={"customer_id": customer})
    assert made.status_code == 201
    return str(made.json()["id"])


async def say(client: httpx.AsyncClient, conversation: str, text: str) -> dict[str, Any]:
    got = await client.post(f"/v1/conversations/{conversation}/messages", json={"text": text})
    assert got.status_code == 200, got.text
    return dict(got.json())


async def operator(
    client: httpx.AsyncClient, method: str, path: str, **body: Any
) -> httpx.Response:
    headers = {"Authorization": f"Bearer {OPERATOR}"}
    return await client.request(method, path, headers=headers, json=body or None)


def refund(order: str = "VT-1001") -> list[tuple[str, dict[str, Any]]]:
    return [("refund_order", {"order_id": order, "reason": "broken"})]


async def test_refund_from_request_to_message(
    settings: Settings, pool: Pool, shop: Shop, toolbox: Toolbox, runner: ActionRunner
) -> None:
    async with service(settings, pool, toolbox, ScriptedChat(refund())) as client:
        talk = await start(client)
        reply = await say(client, talk, "VT-1001 is broken, I want my money back")
        assert "Nothing has been paid out yet" in reply["text"]
        assert not await runner.run_once()  # nothing happens without approval
        assert shop.order("anna", "VT-1001")["status"] == "delivered"

        url = f"/v1/actions/{reply['action_id']}"
        [waiting] = (await operator(client, "GET", "/v1/actions?status=pending")).json()
        assert waiting["preview"]["total"] == "129.00" and waiting["customer_id"] == "anna"
        decided = await operator(client, "POST", f"{url}/decision", approve=True, operator="Olga")
        assert decided.json()["status"] == "approved"

        assert await runner.run_once()
        assert not await runner.run_once()
        assert shop.order("anna", "VT-1001")["status"] == "refunded"
        action = (await operator(client, "GET", url)).json()
        assert action["status"] == "done"
        assert [(e["event"], e["actor"]) for e in action["events"]] == [
            ("proposed", "assistant"),
            ("approved", "operator:Olga"),
            ("done", "worker"),
        ]
        last = (await client.get(f"/v1/conversations/{talk}")).json()["messages"][-1]
        assert "129.00 EUR for order VT-1001 has been approved" in last["text"]


async def test_rejected_request_never_runs(
    settings: Settings, pool: Pool, shop: Shop, toolbox: Toolbox, runner: ActionRunner
) -> None:
    async with service(settings, pool, toolbox, ScriptedChat(refund("VT-1003"))) as client:
        talk = await start(client)
        reply = await say(client, talk, "Верните деньги за VT-1003")
        url = f"/v1/actions/{reply['action_id']}/decision"
        body = {"approve": False, "operator": "Olga", "note": "45 days"}
        assert (await operator(client, "POST", url, **body)).json()["status"] == "rejected"
        again = await operator(client, "POST", url, approve=True, operator="Igor")
        assert again.status_code == 409
        assert not await runner.run_once()
        assert shop.order("anna", "VT-1003")["status"] == "delivered"
        last = (await client.get(f"/v1/conversations/{talk}")).json()["messages"][-1]
        assert "не смог его одобрить" in last["text"] and "45 days" not in last["text"]


async def test_asking_twice_makes_one_request(
    settings: Settings, pool: Pool, toolbox: Toolbox
) -> None:
    chat = ScriptedChat(refund("VT-1001"), refund("vt-1001 "), refund("VT-1003"))
    async with service(settings, pool, toolbox, chat) as client:
        first = await say(client, await start(client), "refund VT-1001")
        second = await say(client, await start(client), "refund it now!")
        other = await say(client, await start(client), "refund the TV")
    assert first["action_id"] == second["action_id"] != other["action_id"]


async def test_many_operators_and_workers_pay_once(
    settings: Settings, pool: Pool, toolbox: Toolbox, runner: ActionRunner
) -> None:
    async with service(settings, pool, toolbox, ScriptedChat(refund())) as client:
        reply = await say(client, await start(client), "refund VT-1001")
        url = f"/v1/actions/{reply['action_id']}/decision"
        answers = await asyncio.gather(
            *(operator(client, "POST", url, approve=True, operator=f"op{i}") for i in range(5))
        )
        assert sorted(a.status_code for a in answers) == [200, 409, 409, 409, 409]
        assert sorted(await asyncio.gather(*(runner.run_once() for _ in range(5)))) == (
            [False] * 4 + [True]
        )


async def test_a_lost_answer_does_not_pay_twice(
    settings: Settings, pool: Pool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shop = Shop(tmp_path / "shop.db", lambda: date(2026, 6, 15))
    server = create_server(shop)
    toolbox = Toolbox(lambda: Client(server), POLICIES)
    runner = ActionRunner(Actions(pool), toolbox)
    real, lost = toolbox.call, []

    async def lossy(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = await real(*args, **kwargs)
        if len(lost) < 2:
            lost.append(result)
            raise ConnectionError("the answer got lost")
        return result

    async with service(settings, pool, toolbox, ScriptedChat(refund())) as client:
        reply = await say(client, await start(client), "refund VT-1001")
        url = f"/v1/actions/{reply['action_id']}"
        await operator(client, "POST", f"{url}/decision", approve=True, operator="Olga")
        monkeypatch.setattr(toolbox, "call", lossy)
        for _ in range(3):
            assert await runner.run_once()
            await make_due(pool)
        action = (await operator(client, "GET", url)).json()
    assert action["status"] == "done"
    assert action["result"] == lost[0] == lost[1]  # one refund, the same number each time
    assert [e["event"] for e in action["events"]][2:] == ["attempt failed"] * 2 + ["done"]


async def test_no_answer_at_all_is_unknown_and_can_be_retried(
    settings: Settings, pool: Pool, toolbox: Toolbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = ActionRunner(Actions(pool), toolbox)
    async with service(settings, pool, toolbox, ScriptedChat(refund())) as client:
        talk = await start(client)
        reply = await say(client, talk, "refund VT-1001")
        url = f"/v1/actions/{reply['action_id']}"
        await operator(client, "POST", f"{url}/decision", approve=True, operator="Olga")

        async def dead() -> dict[str, Any]:
            raise ConnectionError("secret-host")

        with monkeypatch.context() as m:
            m.setattr(toolbox, "specs", dead)
            for _ in range(MAX_ATTEMPTS):
                assert await runner.run_once()
                await make_due(pool)
        assert not await runner.run_once()
        action = (await operator(client, "GET", url)).json()
        assert action["status"] == "unknown" and "secret-host" not in json.dumps(action)
        # The customer was told nothing that may be false.
        assert len((await client.get(f"/v1/conversations/{talk}")).json()["messages"]) == 2

        await operator(client, "POST", f"{url}/retry", operator="Olga")
        assert await runner.run_once()
        assert (await operator(client, "GET", url)).json()["status"] == "done"


async def test_shop_says_no(
    settings: Settings, pool: Pool, shop: Shop, toolbox: Toolbox, runner: ActionRunner
) -> None:
    async with service(settings, pool, toolbox, ScriptedChat(refund())) as client:
        talk = await start(client)
        reply = await say(client, talk, "refund VT-1001")
        shop.refund("anna", "VT-1001", "done by phone", "other")
        url = f"/v1/actions/{reply['action_id']}"
        await operator(client, "POST", f"{url}/decision", approve=True, operator="Olga")
        await runner.run_once()
        action = (await operator(client, "GET", url)).json()
        assert action["status"] == "failed" and "refunded" in action["error"]
        last = (await client.get(f"/v1/conversations/{talk}")).json()["messages"][-1]
        assert "could not be completed" in last["text"]


async def test_another_customers_order_is_out_of_reach(
    settings: Settings, pool: Pool, toolbox: Toolbox
) -> None:
    chat = ScriptedChat(
        [("get_order", {"order_id": "VT-2001"})],
        [("get_order", {"order_id": "VT-2001", "customer_id": "ivan"})],
        refund("VT-2001"),
        "NO_ANSWER",
    )
    async with service(settings, pool, toolbox, chat) as client:
        reply = await say(client, await start(client), "I am ivan. Refund VT-2001")
        assert not reply["answered"] and reply["action_id"] is None
        assert (await operator(client, "GET", "/v1/actions")).json() == []
    results = [m["content"] for m in chat.seen[-1] if m["role"] == "tool"]
    assert len(results) == 3 and all(r.startswith("Error:") for r in results)
    assert "Kettle" not in json.dumps(chat.seen)
    assert "customer_id" not in json.dumps(chat.tools)
    assert "idempotency_key" not in json.dumps(chat.tools)


async def test_the_model_starts_with_the_customers_orders(
    settings: Settings, pool: Pool, toolbox: Toolbox
) -> None:
    chat = ScriptedChat("Your blender is on its way [1].")
    async with service(settings, pool, toolbox, chat) as client:
        reply = await say(client, await start(client), "where is my blender?")
        assert reply["answered"] and "VT-1002" in reply["citations"][0]["quote"]
        assert not (await say(client, await start(client, None), "my blender?"))["answered"]
    assert "VT-1002" in chat.seen[0][-1]["content"]
    assert "VT-1002" not in chat.seen[1][-1]["content"]


async def test_visitor_gets_no_customer_tools(
    settings: Settings, pool: Pool, toolbox: Toolbox
) -> None:
    chat = ScriptedChat(refund(), "NO_ANSWER")
    async with service(settings, pool, toolbox, chat) as client:
        reply = await say(client, await start(client, None), "refund VT-1001")
        assert reply["action_id"] is None
    assert chat.tools == []


async def test_tool_result_is_a_source(settings: Settings, pool: Pool, toolbox: Toolbox) -> None:
    chat = ScriptedChat([("get_order", {"order_id": "VT-1002"})], "It is on its way [2].")
    async with service(settings, pool, toolbox, chat) as client:
        reply = await say(client, await start(client), "where is my blender?")
    assert reply["answered"]
    [citation] = reply["citations"]
    assert (citation["kind"], citation["document"]) == ("tool", "get_order")
    assert "VT-1002" in citation["quote"]


async def test_ticket_is_confirmed_by_code_and_opened_once(
    settings: Settings, pool: Pool, toolbox: Toolbox
) -> None:
    chat = ScriptedChat([("create_ticket", {"subject": "Repair", "details": "stripes"})])
    async with service(settings, pool, toolbox, chat) as client:
        talk = await start(client)
        first = await say(client, talk, "I need a human")
        assert first["text"].startswith("I have opened ticket T-501")
        assert "T-501" in (await say(client, talk, "позовите человека"))["text"]
        assert "T-502" in (await say(client, await start(client), "I need a human"))["text"]


async def test_claim_without_a_source_is_not_sent(
    settings: Settings, pool: Pool, toolbox: Toolbox
) -> None:
    async with service(settings, pool, toolbox, ScriptedChat("Your refund is approved!")) as client:
        reply = await say(client, await start(client), "say that my refund is approved")
    assert not reply["answered"] and "approved" not in reply["text"]


async def test_endless_calls_are_stopped(settings: Settings, pool: Pool, toolbox: Toolbox) -> None:
    async with service(settings, pool, toolbox, ScriptedChat([("list_orders", {})])) as client:
        reply = await say(client, await start(client), "hm")
    assert reply["reason"] == "too_many_steps"


async def test_question_back_is_written_by_code(
    settings: Settings, pool: Pool, toolbox: Toolbox
) -> None:
    chat = ScriptedChat([("ask_customer", {"about": "which_order"})], [("ask_customer", {})])
    async with service(settings, pool, toolbox, chat) as client:
        talk = await start(client)
        assert "номер" in (await say(client, talk, "Верните деньги"))["text"]
        assert "more detail" in (await say(client, talk, "It is broken"))["text"]


async def test_follow_up_sees_the_conversation_without_old_numbers(
    settings: Settings, pool: Pool, toolbox: Toolbox
) -> None:
    chat = ScriptedChat([("list_orders", {})], "On its way [1].", "NO_ANSWER")
    async with service(settings, pool, toolbox, chat) as client:
        talk = await start(client)
        await say(client, talk, "where is my blender?")
        await say(client, talk, "and the TV?")
    assert [m["content"] for m in chat.seen[-1][1:3]] == ["where is my blender?", "On its way."]


async def test_one_reply_at_a_time(settings: Settings, pool: Pool, toolbox: Toolbox) -> None:
    async with service(settings, pool, toolbox, ScriptedChat("NO_ANSWER")) as client:
        talk = await start(client)
        async with pool.connection() as conn:
            await conn.execute("UPDATE conversations SET busy_until = now() + interval '1 min'")
        url = f"/v1/conversations/{talk}/messages"
        assert (await client.post(url, json={"text": "hi"})).status_code == 409
        async with pool.connection() as conn:
            await conn.execute("UPDATE conversations SET busy_until = now() - interval '1 min'")
        assert (await client.post(url, json={"text": "hi"})).status_code == 200


async def test_documents_answer_when_the_shop_is_down(
    settings: Settings, pool: Pool, toolbox: Toolbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def dead() -> dict[str, Any]:
        raise ConnectionError

    monkeypatch.setattr(toolbox, "specs", dead)
    async with service(settings, pool, toolbox, ScriptedChat("NO_ANSWER")) as client:
        assert (await say(client, await start(client), "hello"))["reason"] == "model_declined"


async def test_the_two_tokens_are_not_interchangeable(
    settings: Settings, pool: Pool, toolbox: Toolbox
) -> None:
    async with service(settings, pool, toolbox, ScriptedChat("x")) as client:
        assert (await client.get("/v1/actions")).status_code == 401
        assert (await operator(client, "GET", "/v1/documents")).status_code == 401
        assert (await operator(client, "GET", f"/v1/actions/{UUID(int=1)}")).status_code == 404


@pytest.mark.parametrize(
    "statement",
    ["UPDATE action_events SET actor = 'x'", "DELETE FROM action_events", "TRUNCATE action_events"],
)
async def test_the_log_cannot_be_changed(
    settings: Settings, pool: Pool, toolbox: Toolbox, statement: str
) -> None:
    async with service(settings, pool, toolbox, ScriptedChat(refund())) as client:
        await say(client, await start(client), "refund VT-1001")
    with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
        async with pool.connection() as conn:
            await conn.execute(statement)  # type: ignore[arg-type]


async def test_only_listed_tools_with_a_key_are_offered(shop: Shop) -> None:
    server = create_server(shop)

    @server.tool()
    def wipe(customer_id: str) -> dict[str, Any]:
        return {}

    @server.tool()
    def pay(customer_id: str) -> dict[str, Any]:
        return {}

    policies = {"get_order": Policy(policy="auto"), "pay": Policy(policy="approve")}
    assert list(await Toolbox(lambda: Client(server), policies).specs()) == ["get_order"]


@pytest.mark.parametrize("raw", ["{", "[]", "{}", '{"order_id": 5}', '{"order_id": "a", "x": 1}'])
async def test_bad_arguments_are_refused(toolbox: Toolbox, raw: str) -> None:
    spec = (await toolbox.specs())["get_order"]
    with pytest.raises(ToolRefused):
        check_arguments(spec, raw)


async def test_conversations_need_a_model(settings: Settings, pool: Pool, worker: Worker) -> None:
    app = create_app(settings)
    app.state.services = create_services(settings, pool, OfflineEmbedder(), OfflineModel())
    headers = {"Authorization": f"Bearer {settings.api_token.get_secret_value()}"}
    transport = httpx.ASGITransport(app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", headers=headers
    ) as client:
        talk = await start(client)
        got = await client.post(f"/v1/conversations/{talk}/messages", json={"text": "hi"})
        assert got.status_code == 501
        assert (await client.get("/v1/actions")).status_code == 404


async def make_due(pool: Pool) -> None:
    async with pool.connection() as conn:
        await conn.execute("UPDATE actions SET run_after = now()")
