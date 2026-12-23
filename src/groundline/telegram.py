"""The Telegram channel.

    python -m groundline.telegram

One process asks Telegram for updates, so no public address is needed. What
customers write goes into conversations; whatever appears there is sent back.
A message is never lost; after a crash at the wrong moment it may be sent twice.
"""

import asyncio
import logging
import re
import secrets
import signal
from datetime import timedelta
from typing import Any
from uuid import UUID

import httpx
import psycopg

from groundline.answers import is_russian
from groundline.config import Settings
from groundline.conversations import Conversations, Message
from groundline.db import Pool, create_pool, migrate
from groundline.limits import Limits
from groundline.operators import digest
from groundline.telemetry import DELIVERIES, start_telemetry
from groundline.worker import poll

log = logging.getLogger("groundline.telegram")

LINK_VALID = timedelta(minutes=15)
_LONG_POLL = 25
_MAX_TEXT = 4000  # Telegram allows 4096 UTF-16 units
_MAX_FAILURES = 5
_LOCK = 7_203_115  # arbitrary: only one process may ask for updates

_HELLO = (
    "Hello! Ask me about delivery, returns or your products. /human calls a colleague.",
    "Здравствуйте! Спросите о доставке, возврате или товарах. /human позовёт сотрудника.",
)
_LINKED = (
    "Done, I can see your orders now. How can I help?",
    "Готово, теперь я вижу ваши заказы. Чем помочь?",
)
_BAD_LINK = (
    "This link has expired. Please open a new one on the website.",
    "Ссылка устарела. Откройте новую на сайте.",
)
_TEXT_ONLY = ("I can only read text messages.", "Я понимаю только текстовые сообщения.")
_SLOW_DOWN = (
    "That is too many messages at once. Please wait a minute.",
    "Слишком много сообщений подряд. Подождите минуту.",
)

_FULL = (
    "I have reached my limit for today. Please write again tomorrow.",
    "На сегодня мой лимит исчерпан. Напишите, пожалуйста, завтра.",
)


class TelegramError(Exception):
    """A refusal. Never contains the address of the request: the token is part of it."""

    def __init__(self, code: int, description: str, retry_after: int | None = None) -> None:
        super().__init__(f"{code} {description}")
        self.code = code
        self.retry_after = retry_after


class TelegramClient:
    def __init__(self, http: httpx.AsyncClient, url: str, token: str) -> None:
        self._http = http
        self._base = f"{url}/bot{token}"

    async def call(self, method: str, **parameters: Any) -> Any:
        try:
            response = await self._http.post(
                f"{self._base}/{method}", json=parameters, timeout=_LONG_POLL + 10
            )
            body = response.json()
            if body["ok"]:
                return body["result"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
            raise TelegramError(0, type(e).__name__) from None
        retry_after = (body.get("parameters") or {}).get("retry_after")
        raise TelegramError(
            body.get("error_code", 0), str(body.get("description", "")), retry_after
        )


class Bot:
    def __init__(
        self, pool: Pool, client: TelegramClient, *, daily_messages: int | None = None
    ) -> None:
        self._daily_messages = daily_messages
        self._pool = pool
        self._client = client
        self._conversations = Conversations(pool)
        self._limits = Limits(pool)

    async def receive_once(self) -> bool:
        """Take the next updates. Each is remembered as done only after it was stored."""
        async with self._pool.connection() as conn:
            row = await (await conn.execute("SELECT offset_id FROM telegram_offset")).fetchone()
        updates = await self._client.call(
            "getUpdates",
            offset=row["offset_id"] if row else 0,
            timeout=_LONG_POLL,
            allowed_updates=["message"],
        )
        for update in updates:
            try:
                await self._handle(update.get("message") or {})
            except (psycopg.OperationalError, psycopg.InterfaceError):
                raise  # the database is away: ask for this update again
            except Exception:
                log.exception("update %s skipped", update["update_id"])
            async with self._pool.connection() as conn:
                await conn.execute(
                    "INSERT INTO telegram_offset (offset_id) VALUES (%(next)s)"
                    " ON CONFLICT (one) DO UPDATE SET offset_id = %(next)s",
                    {"next": update["update_id"] + 1},
                )
        return True

    async def _handle(self, message: dict[str, Any]) -> None:
        chat = message.get("chat") or {}
        if chat.get("type") != "private":  # a group would share one customer's orders
            return
        chat_id: int = chat["id"]
        text = str(message.get("text") or "").replace("\0", "").strip()
        language = str((message.get("from") or {}).get("language_code") or "")
        russian = is_russian(text) or language.startswith("ru")
        if not text:
            await self._say(chat_id, _TEXT_ONLY[russian])
            return
        command, _, argument = text.partition(" ")
        if command == "/start":
            if argument:
                linked = await self._link(chat_id, argument.strip())
                await self._say(chat_id, (_LINKED if linked else _BAD_LINK)[russian])
            else:
                await self._say(chat_id, _HELLO[russian])
            return
        if not await self._limits.allow(f"telegram:{chat_id}", 12, timedelta(minutes=1)):
            await self._say(chat_id, _SLOW_DOWN[russian])
            return
        id = await self._conversation(chat_id)
        if command == "/human":
            await self._conversations.call_person(id, russian=russian)
            return
        if not await self._limits.allow_today(self._daily_messages):
            await self._say(chat_id, _FULL[russian])
            return
        await self._conversations.receive(id, text[:2000], f"telegram:{message['message_id']}")
        await self._quietly("sendChatAction", chat_id=chat_id, action="typing")

    async def _say(self, chat_id: int, text: str) -> None:
        await self._quietly("sendMessage", chat_id=chat_id, text=text)

    async def _quietly(self, method: str, **parameters: Any) -> None:
        try:
            await self._client.call(method, **parameters)
        except TelegramError as e:
            log.warning("%s failed: %s", method, e)

    async def _conversation(self, chat_id: int) -> UUID:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT conversation_id FROM telegram_chats WHERE chat_id = %s", [chat_id]
            )
            row = await cur.fetchone()
        return row["conversation_id"] if row else await self._open(chat_id, None)

    async def _open(self, chat_id: int, customer_id: str | None) -> UUID:
        id, _ = await self._conversations.create(customer_id, "telegram")
        async with self._pool.connection() as conn:
            await conn.execute(
                "INSERT INTO telegram_chats (chat_id, conversation_id) VALUES (%(chat)s, %(id)s)"
                " ON CONFLICT (chat_id) DO UPDATE SET conversation_id = %(id)s",
                {"chat": chat_id, "id": id},
            )
        return id

    async def _link(self, chat_id: int, code: str) -> bool:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "DELETE FROM telegram_links WHERE code_hash = %s RETURNING customer_id,"
                " expires_at > now() AS valid",
                [digest(code)],
            )
            row = await cur.fetchone()
        if row is None or not row["valid"]:
            return False
        # A new conversation: what was said before was said by a stranger.
        await self._open(chat_id, row["customer_id"])
        return True

    async def deliver_once(self) -> bool:
        """Send the oldest message that a chat has not got yet."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT t.chat_id, t.conversation_id, t.failures, m.id FROM telegram_chats t
                JOIN LATERAL (SELECT id FROM messages
                    WHERE conversation_id = t.conversation_id AND id > t.delivered_id
                      AND role <> 'customer' ORDER BY id LIMIT 1) m ON true
                WHERE t.send_after <= now() ORDER BY m.id LIMIT 1
                """
            )
            row = await cur.fetchone()
        if row is None:
            return False
        chat_id, id = row["chat_id"], row["id"]
        [message, *_] = await self._conversations.messages(row["conversation_id"], after=id - 1)
        try:
            for part in _parts(_plain(message)):
                await self._client.call("sendMessage", chat_id=chat_id, text=part)
        except TelegramError as e:
            log.warning("message %d not sent: %s", id, e)
            DELIVERIES.labels(str(e.code)).inc()
            # 400 and 403 are final: the chat is gone or the bot was blocked.
            if e.code not in (400, 403) and row["failures"] + 1 < _MAX_FAILURES:
                wait = timedelta(seconds=e.retry_after or 2 * 4 ** row["failures"])
                async with self._pool.connection() as conn:
                    await conn.execute(
                        "UPDATE telegram_chats SET send_after = now() + %s,"
                        " failures = failures + %s WHERE chat_id = %s",
                        [wait, 0 if e.retry_after else 1, chat_id],
                    )
                return True
        else:
            DELIVERIES.labels("ok").inc()
        async with self._pool.connection() as conn:
            await conn.execute(
                "UPDATE telegram_chats SET delivered_id = %s, failures = 0 WHERE chat_id = %s"
                " AND conversation_id = %s",
                [id, chat_id, row["conversation_id"]],
            )
        return True


def _plain(message: Message) -> str:
    """Without Markdown and citation numbers; the documents are named at the end."""
    text = re.sub(r"\s*\[\d+\]", "", message.text).replace("**", "")
    if message.role == "operator":
        text = f"{message.author}: {text}"
    sources = dict.fromkeys(
        f"{c.title} › {c.heading}" if c.heading else c.title
        for c in message.citations
        if c.kind == "document"
    )
    if sources:
        text += ("\n\nИсточники:\n" if is_russian(text) else "\n\nSources:\n") + "\n".join(sources)
    return text


def _parts(text: str) -> list[str]:
    parts = []
    while len(text) > _MAX_TEXT:
        cut = text.rfind("\n", 1, _MAX_TEXT)
        cut = cut if cut > 0 else _MAX_TEXT
        parts.append(text[:cut])
        text = text[cut:].lstrip()
    return [*parts, text]


async def create_link(pool: Pool, customer_id: str) -> str:
    code = secrets.token_urlsafe(24)
    async with pool.connection() as conn:
        await conn.execute("DELETE FROM telegram_links WHERE expires_at <= now()")
        await conn.execute(
            "INSERT INTO telegram_links VALUES (%s, %s, now() + %s)",
            [digest(code), customer_id, LINK_VALID],
        )
    return code


async def _main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its lines contain the token
    settings = Settings()  # type: ignore[call-arg]  # filled from the environment
    token = settings.telegram_token.get_secret_value()
    if not token:
        raise SystemExit("GROUNDLINE_TELEGRAM_TOKEN is not set.")
    start_telemetry(settings, "telegram")
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    url = settings.database_url.get_secret_value()
    async with (
        create_pool(url, max_size=3) as pool,
        httpx.AsyncClient() as http,
        await psycopg.AsyncConnection.connect(url, autocommit=True) as lock,
    ):
        await migrate(pool)
        await lock.execute("SELECT pg_advisory_lock(%s)", [_LOCK])
        client = TelegramClient(http, settings.telegram_url, token)
        bot = Bot(pool, client, daily_messages=settings.daily_messages)
        log.info("receiving messages")
        receiving = asyncio.create_task(poll(bot.receive_once, stop, idle=3))
        await poll(bot.deliver_once, stop, idle=0.5)
        receiving.cancel()


if __name__ == "__main__":
    asyncio.run(_main())
