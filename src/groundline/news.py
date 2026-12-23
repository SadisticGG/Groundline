"""Waiting for changes without asking the database again and again.

PostgreSQL announces every changed conversation (see migration 0004). One
connection per process listens and wakes the requests that wait for it.
"""

import asyncio
import contextlib
import hashlib
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterator

from psycopg import AsyncConnection
from pydantic import BaseModel

log = logging.getLogger("groundline.news")

ANY = "*"
_RETRY = 2.0


class News:
    def __init__(self) -> None:
        self._waiting: defaultdict[str, set[asyncio.Event]] = defaultdict(set)

    async def listen(self, url: str) -> None:
        """Run for as long as the process does."""
        while True:
            try:
                async with await AsyncConnection.connect(url, autocommit=True) as conn:
                    await conn.execute("LISTEN groundline")
                    self._wake_all()  # something may have happened while nobody listened
                    async for note in conn.notifies():
                        self._wake(note.payload)
            except Exception:
                log.exception("not listening for changes")
            await asyncio.sleep(_RETRY)

    def _wake(self, key: str) -> None:
        for event in (*self._waiting.get(key, ()), *self._waiting.get(ANY, ())):
            event.set()

    def _wake_all(self) -> None:
        for events in self._waiting.values():
            for event in events:
                event.set()

    @contextlib.contextmanager
    def _subscribed(self, key: str) -> Iterator[asyncio.Event]:
        event = asyncio.Event()
        self._waiting[key].add(event)
        try:
            yield event
        finally:
            self._waiting[key].discard(event)
            if not self._waiting[key]:
                del self._waiting[key]

    async def newer[T: BaseModel](
        self, key: str, load: Callable[[], Awaitable[T]], version: str | None, wait: float
    ) -> tuple[T, str] | None:
        """What `load` returns once it differs from `version`, or None after `wait` seconds."""
        with self._subscribed(key) as event:
            deadline = asyncio.get_running_loop().time() + wait
            while True:
                event.clear()
                state = await load()
                now = hashlib.sha256(state.model_dump_json().encode()).hexdigest()[:16]
                if now != version:
                    return state, now
                try:
                    async with asyncio.timeout_at(deadline):
                        await event.wait()
                except TimeoutError:
                    return None
