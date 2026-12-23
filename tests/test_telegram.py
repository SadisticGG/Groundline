import logging
from typing import Any

import httpx
import pytest

from groundline.config import Settings
from groundline.db import Pool
from groundline.telegram import Bot, TelegramClient, TelegramError, _parts
from tests.service import ScriptedChat, operator, service, with_services

TOKEN = "123:SECRET"


class FakeTelegram:
    def __init__(self) -> None:
        self.updates: list[dict[str, Any]] = []
        self.sent: list[tuple[int, str]] = []
        self.refuse: list[dict[str, Any]] = []

    def write(self, text: str | None, chat: int = 7, kind: str = "private") -> None:
        n = len(self.updates) + 1
        message = {
            "message_id": n,
            "chat": {"id": chat, "type": kind},
            "from": {"language_code": "en"},
        } | ({"text": text} if text else {"photo": []})
        self.updates.append({"update_id": n, "message": message})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path.startswith(f"/bot{TOKEN}/")
        method = request.url.path.rsplit("/", 1)[1]
        body = __import__("json").loads(request.content)
        if method == "getUpdates":
            new = [u for u in self.updates if u["update_id"] >= body["offset"]]
            return httpx.Response(200, json={"ok": True, "result": new})
        if method == "sendMessage":
            if self.refuse:
                error = self.refuse.pop(0)
                return httpx.Response(error["error_code"], json={"ok": False} | error)
            self.sent.append((body["chat_id"], body["text"]))
        return httpx.Response(200, json={"ok": True, "result": {}})


@pytest.fixture
def telegram() -> FakeTelegram:
    return FakeTelegram()


@pytest.fixture
def bot(pool: Pool, telegram: FakeTelegram) -> Bot:
    http = httpx.AsyncClient(transport=httpx.MockTransport(telegram))
    return Bot(pool, TelegramClient(http, "https://telegram.test", TOKEN))


async def test_question_reply_and_operator(
    settings: Settings, pool: Pool, bot: Bot, telegram: FakeTelegram
) -> None:
    async with service(settings, pool, chat=ScriptedChat("NO_ANSWER")) as client:
        telegram.write("where is my order?")
        await bot.receive_once()
        await bot.receive_once()
        assert await with_services(client).responder.run_once()
        assert not await with_services(client).responder.run_once()
        assert await bot.deliver_once() and not await bot.deliver_once()
        assert telegram.sent == [(7, "I could not find an answer to this in our documentation.")]

        telegram.write("/human")
        await bot.receive_once()
        await bot.deliver_once()
        assert "colleague" in telegram.sent[-1][1]
        [talk] = (await operator(client, "GET", "/conversations")).json()["conversations"]
        assert (talk["channel"], talk["state"]) == ("telegram", "waiting")
        url = f"/conversations/{talk['id']}"
        await operator(client, "POST", f"{url}/take")
        await operator(client, "POST", f"{url}/messages", text="Hi!")
        await bot.deliver_once()
        assert telegram.sent[-1] == (7, "Olga: Hi!")


async def test_an_update_seen_twice_is_stored_once(
    pool: Pool, bot: Bot, telegram: FakeTelegram
) -> None:
    telegram.write("hello")
    await bot.receive_once()
    async with pool.connection() as conn:
        await conn.execute("UPDATE telegram_offset SET offset_id = 0")  # a crash before saving it
    await bot.receive_once()
    async with pool.connection() as conn:
        rows = await (await conn.execute("SELECT text FROM messages")).fetchall()
    assert [r["text"] for r in rows] == ["hello"]


async def test_link_shows_the_customer_once(
    settings: Settings, pool: Pool, bot: Bot, telegram: FakeTelegram
) -> None:
    async with service(settings, pool) as client:
        made = await client.post("/v1/telegram-links", json={"customer_id": "anna"})
        code = made.json()["code"]
        telegram.write(f"/start {code}")
        telegram.write(f"/start {code}", chat=8)
        telegram.write("/start")
        await bot.receive_once()
        assert "see your orders" in telegram.sent[0][1]
        assert telegram.sent[1] == (
            8,
            "This link has expired. Please open a new one on the website.",
        )
        assert "Hello" in telegram.sent[2][1]
        telegram.write("hi")
        await bot.receive_once()
        [talk] = (await operator(client, "GET", "/conversations")).json()["conversations"]
        assert talk["customer_id"] == "anna"


async def test_expired_link(
    settings: Settings, pool: Pool, bot: Bot, telegram: FakeTelegram
) -> None:
    async with service(settings, pool) as client:
        made = await client.post("/v1/telegram-links", json={"customer_id": "anna"})
    async with pool.connection() as conn:
        await conn.execute("UPDATE telegram_links SET expires_at = now()")
    telegram.write(f"/start {made.json()['code']}")
    await bot.receive_once()
    assert "expired" in telegram.sent[0][1]


async def test_groups_and_pictures(pool: Pool, bot: Bot, telegram: FakeTelegram) -> None:
    telegram.write("hello all", kind="group")
    telegram.write(None)
    await bot.receive_once()
    assert telegram.sent == [(7, "I can only read text messages.")]
    async with pool.connection() as conn:
        assert not await (await conn.execute("SELECT id FROM conversations")).fetchall()


async def test_flood_and_slow_down(pool: Pool, bot: Bot, telegram: FakeTelegram) -> None:
    for i in range(13):
        telegram.write(f"message {i}")
    await bot.receive_once()
    assert len(telegram.sent) == 1 and "too many" in telegram.sent[0][1]


async def test_daily_ceiling(pool: Pool, telegram: FakeTelegram) -> None:
    http = httpx.AsyncClient(transport=httpx.MockTransport(telegram))
    client = TelegramClient(http, "https://telegram.test", TOKEN)
    telegram.write("one")
    telegram.write("two")
    await Bot(pool, client, daily_messages=1).receive_once()
    assert [text for _, text in telegram.sent] == [
        "I have reached my limit for today. Please write again tomorrow."
    ]


async def test_refusals(pool: Pool, bot: Bot, telegram: FakeTelegram) -> None:
    telegram.write("/human")
    await bot.receive_once()
    telegram.refuse = [
        {"error_code": 429, "description": "slow", "parameters": {"retry_after": 30}},
        {"error_code": 403, "description": "bot was blocked by the user"},
    ]
    assert await bot.deliver_once()
    assert not await bot.deliver_once()  # waits as told
    async with pool.connection() as conn:
        await conn.execute("UPDATE telegram_chats SET send_after = now()")
    assert await bot.deliver_once()
    assert not await bot.deliver_once()  # blocked: given up
    assert telegram.sent == []


async def test_token_does_not_leak(pool: Pool, caplog: pytest.LogCaptureFixture) -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url}")

    client = TelegramClient(
        httpx.AsyncClient(transport=httpx.MockTransport(broken)), "https://telegram.test", TOKEN
    )
    with caplog.at_level(logging.WARNING), pytest.raises(TelegramError) as e:
        await client.call("getMe")
    assert "SECRET" not in repr(e.value) + caplog.text
    assert e.value.__cause__ is None and e.value.__suppress_context__


def test_long_text_is_split() -> None:
    text = "\n".join(["x" * 90] * 100)
    parts = _parts(text)
    assert all(len(p) <= 4000 for p in parts) and "\n".join(parts) == text
    assert "".join(_parts("y" * 9000)) == "y" * 9000
