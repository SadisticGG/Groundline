"""One conversation, many ways in: the widget, the console, and who may answer when."""

import asyncio
import contextlib
from typing import Any

import httpx
import pytest

from groundline.config import Settings
from groundline.conversations import MAX_FAILURES
from groundline.db import Pool
from groundline.limits import Limits, network
from groundline.operators import Operators
from tests.service import (
    CONSOLE,
    PASSWORD,
    ScriptedChat,
    operator,
    say,
    service,
    sign_in,
    start,
    with_services,
)


@pytest.fixture
def web(settings: Settings) -> Settings:
    return settings.model_copy(update={"widget_origins": "https://shop.example, https://b.example"})


async def open_widget(client: httpx.AsyncClient) -> dict[str, str]:
    opened = await client.post("/v1/widget/conversations", headers={"Authorization": ""})
    assert opened.status_code == 201, opened.text
    return {"Authorization": f"Bearer {opened.json()['token']}"}


async def write(client: httpx.AsyncClient, me: dict[str, str], text: str, key: str) -> int:
    got = await client.post("/v1/widget/messages", json={"text": text, "key": key}, headers=me)
    return got.status_code


async def read(client: httpx.AsyncClient, me: dict[str, str], **query: Any) -> dict[str, Any]:
    got = await client.get("/v1/widget/conversation", headers=me, params=query)
    assert got.status_code == 200
    return dict(got.json())


async def test_visitor_asks_and_is_answered(web: Settings, pool: Pool) -> None:
    async with service(web, pool, chat=ScriptedChat("NO_ANSWER")) as client:
        me = await open_widget(client)
        assert await write(client, me, "Hello?", "k1") == 202
        assert await write(client, me, "Hello?", "k1") == 202  # the browser tried again
        waiting = await read(client, me)
        assert waiting["replying"] and [m["text"] for m in waiting["messages"]] == ["Hello?"]
        assert await with_services(client).responder.run_once()
        assert not await with_services(client).responder.run_once()
        done = await read(client, me)
        assert not done["replying"]
        assert [m["role"] for m in done["messages"]] == ["customer", "assistant"]


async def test_a_token_opens_one_conversation(web: Settings, pool: Pool) -> None:
    async with service(web, pool) as client:
        one, two = await open_widget(client), await open_widget(client)
        await write(client, one, "secret", "k")
        assert (await read(client, two))["messages"] == []
        for wrong in ("Bearer nope", "", client.headers["Authorization"]):
            got = await client.get("/v1/widget/conversation", headers={"Authorization": wrong})
            assert got.status_code == 401
        # And it opens nothing else.
        assert (await client.get("/v1/documents", headers=one)).status_code == 401
        assert (await client.get("/v1/console/conversations", headers=one)).status_code == 401


async def test_site_opens_the_conversation_of_its_customer(web: Settings, pool: Pool) -> None:
    async with service(web, pool) as client:
        made = (await client.post("/v1/conversations", json={"customer_id": "anna"})).json()
        me = {"Authorization": f"Bearer {made['token']}"}
        await write(client, me, "hi", "k")
        view = (await client.get(f"/v1/conversations/{made['id']}")).json()
        assert view["customer_id"] == "anna" and view["messages"][0]["text"] == "hi"


async def test_visitors_need_a_configured_widget(settings: Settings, pool: Pool) -> None:
    async with service(settings, pool) as client:
        assert (await client.post("/v1/widget/conversations")).status_code == 404


async def test_only_listed_sites_may_use_the_widget(web: Settings, pool: Pool) -> None:
    async with service(web, pool) as client:

        async def preflight(origin: str, path: str = "/v1/widget/messages") -> httpx.Response:
            return await client.options(
                path,
                headers={
                    "Origin": origin,
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "authorization,content-type",
                },
            )

        allowed = "access-control-allow-origin"
        assert (await preflight("https://b.example")).headers[allowed] == "https://b.example"
        assert allowed not in (await preflight("https://evil.example")).headers
        # The header that guards the console is not granted to anybody.
        refused = await client.options(
            "/v1/console/session",
            headers={
                "Origin": "https://b.example",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "x-groundline",
            },
        )
        assert refused.status_code == 400
        got = await client.get("/healthz", headers={"Origin": "https://b.example"})
        assert "access-control-allow-credentials" not in got.headers


async def test_operator_takes_over_and_gives_back(web: Settings, pool: Pool) -> None:
    chat = ScriptedChat("NO_ANSWER")
    async with service(web, pool, chat=chat) as client:
        responder = with_services(client).responder
        me = await open_widget(client)
        await write(client, me, "позовите человека", "k1")
        await client.post("/v1/widget/person", json={"language": "ru"}, headers=me)
        await client.post("/v1/widget/person", json={"language": "ru"}, headers=me)
        view = await read(client, me)
        assert view["state"] == "waiting" and not view["replying"]
        assert [m["text"] for m in view["messages"]][1:] == ["Я позвал коллегу. Он ответит здесь."]
        assert not await responder.run_once()

        [first] = (await operator(client, "GET", "/conversations")).json()["conversations"]
        url = f"/conversations/{first['id']}"
        assert (await operator(client, "POST", f"{url}/messages", text="hi")).status_code == 409
        assert (await operator(client, "POST", f"{url}/take")).status_code == 204
        assert (await operator(client, "POST", f"{url}/messages", text="Я Ольга")).is_success
        await write(client, me, "спасибо", "k2")
        assert not await responder.run_once()
        view = await read(client, me)
        assert view["state"] == "human" and view["operator"] == "Olga"
        assert (view["messages"][2]["role"], view["messages"][2]["author"]) == ("operator", "Olga")

        assert (await operator(client, "POST", f"{url}/give-back")).status_code == 204
        assert not await responder.run_once()  # nothing is owed for what the operator handled
        await write(client, me, "ещё вопрос", "k3")
        assert await responder.run_once()
        # The assistant knows what the operator said.
        assert "Я Ольга" in [m["content"] for m in chat.seen[-1]]
        assert "ещё вопрос" in chat.seen[-1][-1]["content"]


async def test_a_reply_in_the_making_is_dropped_on_takeover(web: Settings, pool: Pool) -> None:
    async with service(web, pool, chat=ScriptedChat("NO_ANSWER")) as client:
        services = with_services(client)
        me = await open_widget(client)
        await write(client, me, "question", "k1")
        turn = await services.conversations.claim()
        assert turn
        url = f"/conversations/{turn.conversation.id}"
        assert (await operator(client, "POST", f"{url}/take")).is_success
        await services.responder.handle(turn)
        assert [m["role"] for m in (await read(client, me))["messages"]] == ["customer"]


async def test_two_operators_cannot_have_one_conversation(web: Settings, pool: Pool) -> None:
    async with service(web, pool) as olga, service(web, pool) as igor:
        await sign_in(olga)
        await sign_in(igor, "igor", "agent")
        id = await start(olga)
        assert (await operator(olga, "POST", f"/conversations/{id}/take")).is_success
        refused = await operator(igor, "POST", f"/conversations/{id}/take")
        assert refused.status_code == 409 and "Olga has it" in refused.text
        for action in ("give-back", "messages"):
            path = f"/conversations/{id}/{action}"
            assert (await operator(igor, "POST", path, text="x")).status_code == 409


async def test_message_sent_during_a_reply_gets_its_own(web: Settings, pool: Pool) -> None:
    chat = ScriptedChat("NO_ANSWER")
    async with service(web, pool, chat=chat) as client:
        services = with_services(client)
        me = await open_widget(client)
        await write(client, me, "first", "k1")
        turn = await services.conversations.claim()
        assert turn
        await write(client, me, "second", "k2")
        assert await services.conversations.claim() is None  # one reply at a time
        await services.responder.handle(turn)
        assert await services.responder.run_once()
        assert not await services.responder.run_once()
        assert "second" in chat.seen[-1][-1]["content"]
        assert "first" not in chat.seen[-1][-1]["content"]
        # Two quick messages are one question.
        await write(client, me, "third", "k3")
        await write(client, me, "fourth", "k4")
        assert await services.responder.run_once() and not await services.responder.run_once()
        assert "third\nfourth" in chat.seen[-1][-1]["content"]


async def test_a_slow_worker_cannot_overwrite_a_newer_reply(web: Settings, pool: Pool) -> None:
    async with service(web, pool, chat=ScriptedChat("NO_ANSWER")) as client:
        services = with_services(client)
        me = await open_widget(client)
        await write(client, me, "question", "k1")
        slow = await services.conversations.claim()
        await make_due(pool)
        fast = await services.conversations.claim()
        assert slow and fast
        await services.responder.handle(fast)
        await services.responder.handle(slow)
        roles = [m["role"] for m in (await read(client, me))["messages"]]
        assert roles == ["customer", "assistant"]


async def test_a_broken_model_ends_with_a_person(web: Settings, pool: Pool) -> None:
    async with service(web, pool, chat=ScriptedChat(RuntimeError("key sk-1"))) as client:
        me = await open_widget(client)
        await write(client, me, "вопрос", "k1")
        for _ in range(MAX_FAILURES):
            assert (await read(client, me))["state"] == "bot"
            assert await with_services(client).responder.run_once()
            await make_due(pool)
        view = await read(client, me)
        assert view["state"] == "waiting"
        assert "Я позвал коллегу" in view["messages"][-1]["text"]
        assert "sk-1" not in str(view)


async def test_waiting_customers_come_first(web: Settings, pool: Pool) -> None:
    async with service(web, pool, chat=ScriptedChat("NO_ANSWER")) as client:
        for text in ("one", "two", "three"):
            me = await open_widget(client)
            await write(client, me, text, "k")
            if text != "three":
                await client.post("/v1/widget/person", json={}, headers=me)
        inbox = (await operator(client, "GET", "/conversations")).json()["conversations"]
        assert [c["state"] for c in inbox] == ["waiting", "waiting", "bot"]
        assert inbox[0]["created_at"] < inbox[1]["created_at"]


async def test_roles(web: Settings, pool: Pool) -> None:
    async with service(web, pool) as client:
        await sign_in(client, "igor", "agent")
        nobody = "/actions/00000000-0000-0000-0000-000000000000"
        assert (await operator(client, "GET", nobody)).status_code == 404
        for path in ("decision", "retry"):
            got = await operator(client, "POST", f"{nobody}/{path}", approve=True)
            assert got.status_code == 403


async def test_sessions(web: Settings, pool: Pool) -> None:
    async with service(web, pool) as client:
        body = {"login": "Olga", "password": PASSWORD}
        assert (await client.post("/v1/console/session", json=body)).status_code == 403
        got = await client.post("/v1/console/session", json=body, headers=CONSOLE)
        assert got.status_code == 401
        await sign_in(client)
        # The cookie alone is not enough to change anything.
        assert (await client.get("/v1/console/session")).json()["name"] == "Olga"
        id = await start(client)
        assert (await client.post(f"/v1/console/conversations/{id}/take")).status_code == 403
        cookie = client.cookies["groundline_session"]
        assert (await operator(client, "DELETE", "/session")).status_code == 204
        client.cookies.set("groundline_session", cookie, domain="test.local", path="/")
        assert (await client.get("/v1/console/session")).status_code == 401


async def test_cookie_flags(web: Settings, pool: Pool) -> None:
    async with service(web, pool) as client:
        await with_services(client).operators.add("olga", "Olga", "agent", PASSWORD)
        body = {"login": "olga", "password": PASSWORD}
        got = await client.post("/v1/console/session", json=body, headers=CONSOLE)
        cookie = got.headers["set-cookie"].lower()
        for flag in ("httponly", "secure", "samesite=strict", "path=/v1/console"):
            assert flag in cookie


async def test_new_password_and_disabling_end_sessions(pool: Pool) -> None:
    operators = Operators(pool)
    assert await operators.add("olga", "Olga", "agent", PASSWORD)
    assert not await operators.add("Olga", "Eve", "approver", "another password")
    one = await operators.sign_in("OLGA", PASSWORD)
    assert one and await operators.of_session(one[1])
    assert await operators.set_password("olga", "new password 1")
    assert await operators.of_session(one[1]) is None
    assert await operators.sign_in("olga", PASSWORD) is None
    two = await operators.sign_in("olga", "new password 1")
    assert two and await operators.disable("olga")
    assert await operators.of_session(two[1]) is None
    assert await operators.sign_in("olga", "new password 1") is None


async def test_guessing_passwords_is_slowed_down(web: Settings, pool: Pool) -> None:
    async with service(web, pool) as client:
        body = {"login": "olga", "password": "wrong"}
        codes = [
            (await client.post("/v1/console/session", json=body, headers=CONSOLE)).status_code
            for _ in range(11)
        ]
        assert codes == [401] * 10 + [429]


async def test_flooding_is_slowed_down(web: Settings, pool: Pool) -> None:
    async with service(web, pool) as client:
        me = await open_widget(client)
        codes = [await write(client, me, "x", f"k{i}") for i in range(13)]
        assert codes == [202] * 12 + [429]


async def test_limit_starts_again_and_is_exact(pool: Pool) -> None:
    from datetime import timedelta

    limits = Limits(pool)
    hour = timedelta(hours=1)
    allowed = await asyncio.gather(*(limits.allow("k", 5, hour) for _ in range(12)))
    assert sum(allowed) == 5
    async with pool.connection() as conn:
        await conn.execute("UPDATE rate_limits SET window_end = now()")
    assert await limits.allow("k", 5, hour)
    async with pool.connection() as conn:
        await conn.execute("UPDATE rate_limits SET window_end = now()")
    await limits.sweep_once()
    async with pool.connection() as conn:
        assert not await (await conn.execute("SELECT * FROM rate_limits")).fetchall()


@pytest.mark.parametrize(
    ("address", "counted"),
    [
        ("203.0.113.7", "203.0.113.7"),
        ("::ffff:203.0.113.7", "203.0.113.7"),
        ("2001:db8:1:2:3:4:5:6", "2001:0db8:0001:0002"),
        (None, "unknown"),
        ("testclient", "unknown"),
    ],
)
def test_addresses_are_counted_by_customer(address: str | None, counted: str) -> None:
    assert network(address) == counted


async def test_news_arrive_at_once(web: Settings, pool: Pool) -> None:
    async with service(web, pool) as client:
        news = with_services(client).news
        listening = asyncio.create_task(news.listen(pool.conninfo))
        try:
            await asyncio.sleep(0.3)
            me = await open_widget(client)
            version = (await read(client, me))["version"]
            nothing = await client.get(
                "/v1/widget/conversation", headers=me, params={"version": version, "wait": 0.1}
            )
            assert nothing.status_code == 204 and nothing.content == b""
            waiting = asyncio.create_task(read(client, me, version=version, wait=20))
            await asyncio.sleep(0.2)
            assert not waiting.done()
            await write(client, me, "news", "k1")
            async with asyncio.timeout(2):
                fresh = await waiting
            assert fresh["messages"][0]["text"] == "news" and fresh["version"] != version
        finally:
            listening.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await listening


async def test_tool_results_stay_inside(web: Settings, pool: Pool) -> None:
    """The widget says that order data was used, not what the shop system returned."""
    from groundline.answers import Citation
    from groundline.conversations import Message
    from groundline.widget import _view

    citation = Citation(
        number=2,
        kind="tool",
        document_id=None,
        document="get_order",
        title="get_order",
        heading="",
        page=None,
        quote='{"internal": 1}',
    )
    message = Message(
        id=1,
        role="assistant",
        text="On its way [2]",
        citations=[citation],
        created_at="2026-01-01T00:00:00Z",  # type: ignore[arg-type]
    )
    shown = _view(message).model_dump_json()
    assert "get_order" not in shown and "internal" not in shown


async def test_works_without_a_language_model(web: Settings, pool: Pool) -> None:
    async with service(web, pool) as client:
        assert not (await say(client, await start(client), "anything?"))["answered"]


async def test_a_ceiling_for_all_strangers_together(web: Settings, pool: Pool) -> None:
    web = web.model_copy(update={"daily_messages": 3})
    async with service(web, pool) as client:
        one, two = await open_widget(client), await open_widget(client)
        codes = [await write(client, me, "x", f"k{i}") for i, me in enumerate([one, two, one, two])]
        assert codes == [202, 202, 202, 503]
        # The company's own backend is not a stranger.
        id = await start(client)
        got = await client.post(f"/v1/conversations/{id}/messages", json={"text": "hi"})
        assert got.status_code == 202


async def test_old_messages_are_deleted(web: Settings, pool: Pool) -> None:
    async with service(web, pool, chat=ScriptedChat("NO_ANSWER")) as client:
        conversations = with_services(client).conversations
        old, fresh = await open_widget(client), await open_widget(client)
        await write(client, old, "old", "k")
        await write(client, fresh, "fresh", "k")
        async with pool.connection() as conn:
            await conn.execute(
                "UPDATE conversations SET updated_at = now() - interval '31 days',"
                " reply_after = NULL"
                " WHERE id = (SELECT conversation_id FROM messages WHERE text = 'old')"
            )
        assert await conversations.forget(30) == 1
        assert (await read(client, old))["messages"] == []
        assert len((await read(client, fresh))["messages"]) == 1
        # The customer may still come back.
        await write(client, old, "again", "k2")
        assert await with_services(client).responder.run_once()


async def make_due(pool: Pool) -> None:
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE conversations SET reply_after = now() WHERE reply_after IS NOT NULL"
        )
