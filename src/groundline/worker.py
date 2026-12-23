"""The background process: indexes documents, answers customers, carries out actions."""

import asyncio
import contextlib
import logging
import signal
from collections.abc import Awaitable, Callable
from datetime import timedelta
from functools import partial

from groundline.actions import ActionRunner
from groundline.chunking import chunk
from groundline.config import Settings
from groundline.db import create_pool, migrate
from groundline.documents import MAX_ATTEMPTS, Documents, Job
from groundline.embeddings import Embedder, create_embedder
from groundline.extract import ExtractError, extract_isolated
from groundline.screening import Screener, create_screener
from groundline.services import Services, services_from
from groundline.telemetry import INDEXED, measure, span, start_telemetry
from groundline.tools import create_toolbox

log = logging.getLogger("groundline.worker")

MAX_CHUNKS = 5000


class Worker:
    def __init__(
        self, documents: Documents, embedder: Embedder, screener: Screener, settings: Settings
    ) -> None:
        self._documents = documents
        self._embedder = embedder
        self._screener = screener
        self._settings = settings

    async def run_once(self) -> bool:
        """Handle one job. False if the queue was empty."""
        job = await self._documents.claim()
        if job is None:
            return False
        if job.attempts > MAX_ATTEMPTS:  # it kept killing the worker
            await self._documents.fail(job, "Indexing was interrupted too many times.")
            return True
        outcome = "error"
        try:
            with span("index", document=str(job.id)):
                await self._index(job)
            outcome = "ok"
        except ExtractError as e:
            log.info("document %s rejected: %s", job.id, e)
            await self._documents.fail(job, str(e))
            outcome = "rejected"
        except Exception:
            # The cause goes to the log only: it may name hosts or keys.
            log.exception("document %s failed, attempt %d", job.id, job.attempts)
            retry = job.attempts < MAX_ATTEMPTS
            await self._documents.fail(
                job,
                "Indexing failed." + (" It will be retried." if retry else ""),
                retry_in=timedelta(seconds=5 * 4 ** (job.attempts - 1)) if retry else None,
            )
        INDEXED.labels(outcome).inc()
        return True

    async def _index(self, job: Job) -> None:
        extracted = await asyncio.to_thread(
            extract_isolated, job.content, job.kind, job.name, self._settings.extract_timeout
        )
        chunks = chunk(extracted.sections, self._settings.chunk_chars)
        if len(chunks) > MAX_CHUNKS:
            raise ExtractError("The file has too much text; split it into several documents.")
        # The title and heading go into the vector: "5 days" alone means little.
        vectors = await self._embedder.embed(
            [f"{extracted.title}\n{c.heading}\n{c.content}" for c in chunks]
        )
        quarantined = await self._screener.suspicious([f"{c.heading}\n{c.content}" for c in chunks])
        if any(quarantined):
            log.warning("document %s: %d chunks quarantined", job.id, sum(quarantined))
        if await self._documents.complete(
            job, extracted.title, chunks, vectors, quarantined, self._embedder.model
        ):
            log.info("document %s indexed: %d chunks", job.id, len(chunks))
        else:
            log.info("document %s changed while being indexed, result dropped", job.id)

    async def run(self, stop: asyncio.Event) -> None:
        requeued = await self._documents.requeue_other_models(self._embedder.model)
        if requeued:
            log.info("embedding model changed, re-indexing %d documents", requeued)
        await poll(self.run_once, stop)


async def poll(
    step: Callable[[], Awaitable[bool]], stop: asyncio.Event, *, idle: float = 1
) -> None:
    """Call `step` until told to stop, with a pause whenever it finds nothing to do."""
    while not stop.is_set():
        try:
            busy = await step()
        except Exception:  # the database is away: keep trying
            log.exception("queue unavailable")
            busy = False
        if not busy:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), idle)


async def housekeeping(services: Services, settings: Settings) -> bool:
    await services.limits.sweep_once()
    await measure(services.pool)
    if settings.retention_days and (
        gone := await services.conversations.forget(settings.retention_days)
    ):
        log.info("%d old messages deleted", gone)
    return False


async def _main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for name in ("httpx", "httpx2"):  # one line per embedding call is noise
        logging.getLogger(name).setLevel(logging.WARNING)
    settings = Settings()  # type: ignore[call-arg]  # filled from the environment
    start_telemetry(settings, "worker")
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    async with create_pool(
        settings.database_url.get_secret_value(), max_size=4 + settings.responders
    ) as pool:
        await migrate(pool)
        worker = Worker(
            Documents(pool), create_embedder(settings), create_screener(settings), settings
        )
        # Apart from each other: indexing must not delay a reply or a refund.
        services = services_from(settings, pool)
        loops = [worker.run(stop), poll(partial(housekeeping, services, settings), stop, idle=15)]
        loops += [
            poll(services.responder.run_once, stop, idle=0.3) for _ in range(settings.responders)
        ]
        if toolbox := create_toolbox(settings):
            loops.append(poll(ActionRunner(services.actions, toolbox).run_once, stop))
        await asyncio.gather(*loops)


if __name__ == "__main__":
    asyncio.run(_main())
