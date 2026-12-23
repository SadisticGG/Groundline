"""Documents and their indexing queue, both in the `documents` table."""

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from psycopg.rows import class_row
from pydantic import BaseModel

from groundline.chunking import Chunk
from groundline.db import Pool
from groundline.extract import Kind

MAX_ATTEMPTS = 4
LEASE = timedelta(minutes=10)

type Status = Literal["pending", "processing", "ready", "failed"]


class Document(BaseModel):
    id: UUID
    name: str
    kind: Kind
    title: str
    status: Status
    error: str | None
    version: int
    size: int
    chunks: int
    # Chunks kept out of answers because they try to instruct the assistant.
    quarantined: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class Job:
    """One claimed attempt. `version` and `attempts` prove it is still ours."""

    id: UUID
    name: str
    kind: Kind
    content: bytes
    version: int
    attempts: int


_SELECT = """
SELECT d.id, d.name, d.kind, d.title, d.status, d.error, d.version,
       length(d.content) AS size, d.created_at, d.updated_at,
       (SELECT count(*) FROM chunks c WHERE c.document_id = d.id) AS chunks,
       (SELECT count(*) FROM chunks c WHERE c.document_id = d.id AND c.quarantined) AS quarantined
FROM documents d
"""


class Documents:
    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    async def put(self, name: str, kind: Kind, content: bytes) -> tuple[Document, bool]:
        """Add a document or replace the one with this name; queue it for indexing.

        Uploading the same bytes again changes nothing, unless indexing had
        failed. The flag tells whether there is work to do. The old text stays
        searchable until the new one is indexed.
        """
        digest = hashlib.sha256(content).digest()
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO documents AS d (name, kind, title, content, sha256)
                VALUES (%(name)s, %(kind)s, %(name)s, %(content)s, %(sha)s)
                ON CONFLICT (name) DO UPDATE
                SET kind = excluded.kind, content = excluded.content, sha256 = excluded.sha256,
                    version = d.version + 1, status = 'pending', error = NULL,
                    attempts = 0, run_after = now(), updated_at = now()
                WHERE d.sha256 <> excluded.sha256 OR d.status = 'failed'
                RETURNING d.id
                """,
                {"name": name, "kind": kind, "content": content, "sha": digest},
            )
            changed = await cur.fetchone() is not None
            doc_cur = conn.cursor(row_factory=class_row(Document))
            await doc_cur.execute(_SELECT + "WHERE d.name = %s", [name])
            doc = await doc_cur.fetchone()
        if doc is None:  # deleted between the two statements
            return await self.put(name, kind, content)
        return doc, changed

    async def browse(self, limit: int, offset: int) -> list[Document]:
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=class_row(Document))
            await cur.execute(_SELECT + "ORDER BY d.name LIMIT %s OFFSET %s", [limit, offset])
            return await cur.fetchall()

    async def get(self, id: UUID) -> Document | None:
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=class_row(Document))
            await cur.execute(_SELECT + "WHERE d.id = %s", [id])
            return await cur.fetchone()

    async def delete(self, id: UUID) -> bool:
        async with self._pool.connection() as conn:
            cur = await conn.execute("DELETE FROM documents WHERE id = %s", [id])
            return cur.rowcount > 0

    async def requeue_other_models(self, model: str) -> int:
        """Queue documents whose vectors were made by another embedding model."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE documents d
                SET status = 'pending', attempts = 0, run_after = now(), updated_at = now()
                WHERE status = 'ready' AND EXISTS (
                    SELECT 1 FROM chunks c WHERE c.document_id = d.id AND c.embedding_model <> %s)
                """,
                [model],
            )
            return cur.rowcount

    async def claim(self) -> Job | None:
        """Take the next job, or one whose worker died and let the lease run out."""
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=class_row(Job))
            await cur.execute(
                """
                UPDATE documents
                SET status = 'processing', attempts = attempts + 1, run_after = now() + %s,
                    updated_at = now()
                WHERE id = (
                    SELECT id FROM documents
                    WHERE status IN ('pending', 'processing') AND run_after <= now()
                    ORDER BY run_after FOR UPDATE SKIP LOCKED LIMIT 1)
                RETURNING id, name, kind, content, version, attempts
                """,
                [LEASE],
            )
            return await cur.fetchone()

    async def complete(
        self,
        job: Job,
        title: str,
        chunks: list[Chunk],
        vectors: list[list[float]],
        quarantined: list[bool],
        model: str,
    ) -> bool:
        """Swap in the new chunks. False if the job is no longer ours."""
        async with self._pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                """
                UPDATE documents SET status = 'ready', title = %s, error = NULL, updated_at = now()
                WHERE id = %s AND version = %s AND attempts = %s AND status = 'processing'
                """,
                [title, job.id, job.version, job.attempts],
            )
            if cur.rowcount == 0:
                return False
            await conn.execute("DELETE FROM chunks WHERE document_id = %s", [job.id])
            # The 'russian' configuration stems Latin words as English, so it
            # serves both languages. ё is folded because people rarely type it.
            await conn.cursor().executemany(
                """
                INSERT INTO chunks (document_id, ordinal, heading, page, content,
                                    quarantined, embedding_model, embedding, tsv)
                VALUES (%(doc)s, %(ordinal)s, %(heading)s, %(page)s, %(content)s,
                        %(quarantined)s, %(model)s, %(vector)s::vector,
                        setweight(to_tsvector('russian', translate(%(context)s, 'ёЁ', 'еЕ')), 'A')
                        || to_tsvector('russian', translate(%(content)s, 'ёЁ', 'еЕ')))
                """,
                [
                    {
                        "doc": job.id,
                        "ordinal": i,
                        "heading": c.heading,
                        "page": c.page,
                        "content": c.content,
                        "context": f"{title} {c.heading}",
                        "model": model,
                        "vector": str(v),
                        "quarantined": q,
                    }
                    for i, (c, v, q) in enumerate(zip(chunks, vectors, quarantined, strict=True))
                ],
            )
            return True

    async def fail(self, job: Job, error: str, *, retry_in: timedelta | None = None) -> None:
        """Record a failure; with `retry_in` the job goes back to the queue."""
        async with self._pool.connection() as conn:
            await conn.execute(
                """
                UPDATE documents
                SET status = %s, error = %s, run_after = now() + %s, updated_at = now()
                WHERE id = %s AND version = %s AND attempts = %s AND status = 'processing'
                """,
                [
                    "pending" if retry_in is not None else "failed",
                    error,
                    retry_in or timedelta(0),
                    job.id,
                    job.version,
                    job.attempts,
                ],
            )
