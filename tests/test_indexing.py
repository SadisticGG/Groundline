import asyncio

import pytest

from groundline.config import Settings
from groundline.db import Pool
from groundline.documents import MAX_ATTEMPTS, Documents
from groundline.embeddings import OfflineEmbedder
from groundline.screening import OfflineScreener
from groundline.worker import Worker


class BrokenEmbedder(OfflineEmbedder):
    async def embed(self, texts: list[str]) -> list[list[float]]:
        raise RuntimeError("secret-host refused the connection")


async def make_due(pool: Pool) -> None:
    async with pool.connection() as conn:
        await conn.execute("UPDATE documents SET run_after = now()")


async def chunk_texts(pool: Pool) -> list[str]:
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT content FROM chunks ORDER BY document_id, ordinal")
        return [r["content"] for r in await cur.fetchall()]


async def test_upload_is_indexed(documents: Documents, worker: Worker) -> None:
    doc, changed = await documents.put("a.md", "markdown", b"# Title\n\nText\n\n## More\n\nRest")
    assert changed and doc.status == "pending"
    assert await worker.run_once()
    assert not await worker.run_once()
    ready = await documents.get(doc.id)
    assert ready and (ready.status, ready.title, ready.chunks) == ("ready", "Title", 2)


async def test_same_bytes_are_not_indexed_again(documents: Documents, worker: Worker) -> None:
    await documents.put("a.txt", "text", b"one")
    await worker.run_once()
    doc, changed = await documents.put("a.txt", "text", b"one")
    assert not changed and doc.status == "ready" and doc.version == 1


async def test_old_text_stays_until_the_new_one_is_ready(
    pool: Pool, documents: Documents, worker: Worker
) -> None:
    await documents.put("a.txt", "text", b"old")
    await worker.run_once()
    await documents.put("a.txt", "text", b"new")
    assert await chunk_texts(pool) == ["old"]
    await worker.run_once()
    assert await chunk_texts(pool) == ["new"]


async def test_result_for_a_replaced_upload_is_dropped(
    pool: Pool, documents: Documents, worker: Worker
) -> None:
    await documents.put("a.txt", "text", b"first")
    stale = await documents.claim()
    assert stale
    await documents.put("a.txt", "text", b"second")
    assert not await documents.complete(stale, "t", [], [], [], "m")
    await documents.fail(stale, "late failure")
    await worker.run_once()
    assert await chunk_texts(pool) == ["second"]


async def test_two_workers_never_take_the_same_job(documents: Documents) -> None:
    for i in range(6):
        await documents.put(f"{i}.txt", "text", b"x")
    jobs = await asyncio.gather(*(documents.claim() for _ in range(8)))
    ids = [j.id for j in jobs if j]
    assert len(ids) == len(set(ids)) == 6


async def test_job_of_a_dead_worker_is_taken_over(pool: Pool, documents: Documents) -> None:
    await documents.put("a.txt", "text", b"x")
    first = await documents.claim()
    assert first and await documents.claim() is None
    await make_due(pool)  # the lease ran out
    second = await documents.claim()
    assert second and second.attempts == 2
    assert not await documents.complete(first, "t", [], [], [], "m")


async def test_job_that_kills_workers_is_given_up(
    pool: Pool, documents: Documents, worker: Worker
) -> None:
    doc, _ = await documents.put("a.txt", "text", b"x")
    for _ in range(MAX_ATTEMPTS):
        assert await documents.claim()
        await make_due(pool)
    await worker.run_once()
    got = await documents.get(doc.id)
    assert got and got.status == "failed"


async def test_failed_embedding_is_retried_and_hides_the_cause(
    pool: Pool, documents: Documents, settings: Settings
) -> None:
    broken = Worker(documents, BrokenEmbedder(), OfflineScreener(), settings)
    doc, _ = await documents.put("a.txt", "text", b"x")
    for attempt in range(1, MAX_ATTEMPTS + 1):
        assert await broken.run_once()
        got = await documents.get(doc.id)
        assert got and got.error and "secret-host" not in got.error
        assert got.status == ("pending" if attempt < MAX_ATTEMPTS else "failed")
        assert not await broken.run_once()  # waits before the next attempt
        await make_due(pool)


async def test_unreadable_file_fails_at_once_and_can_be_uploaded_again(
    documents: Documents, worker: Worker
) -> None:
    doc, _ = await documents.put("a.pdf", "pdf", b"junk")
    await worker.run_once()
    got = await documents.get(doc.id)
    assert got and (got.status, got.error) == ("failed", "The PDF is damaged.")
    _, changed = await documents.put("a.pdf", "pdf", b"junk")
    assert changed


async def test_new_embedding_model_reindexes(documents: Documents, worker: Worker) -> None:
    await documents.put("a.txt", "text", b"x")
    await worker.run_once()
    assert await documents.requeue_other_models(OfflineEmbedder.model) == 0
    assert await documents.requeue_other_models("other") == 1


async def test_delete_removes_the_chunks(pool: Pool, documents: Documents, worker: Worker) -> None:
    doc, _ = await documents.put("a.txt", "text", b"x")
    await worker.run_once()
    assert await documents.delete(doc.id) and not await documents.delete(doc.id)
    assert await chunk_texts(pool) == []


@pytest.mark.parametrize("text", ["", "??", "a b"])
async def test_offline_vector_is_never_zero(text: str, embedder: OfflineEmbedder) -> None:
    [vector] = await embedder.embed([text])
    assert any(vector)
