"""Hybrid retrieval: vectors find meaning, full-text search finds exact words.

Order numbers, model names and rare terms are where vectors are weak; other
wording is where word search is weak. Reciprocal rank fusion merges the two
lists by position, so their scores never have to be comparable.

Fusion alone buries a passage in another language than the question: the words
cannot match, while unrelated passages collect points for "order" or "pay".
So the best third of each list always gets a place.
"""

import logging
from typing import Literal
from uuid import UUID

from psycopg.rows import class_row
from pydantic import BaseModel

from groundline.db import Pool
from groundline.embeddings import Embedder

log = logging.getLogger("groundline.search")

type Mode = Literal["hybrid", "vectors", "words"]

_SQL = """
WITH q AS (
    -- Questions are sentences: any shared word may match, ranking sorts it out.
    SELECT replace(plainto_tsquery('russian', translate(%(query)s, 'ёЁ', 'еЕ'))::text,
                   '&', '|')::tsquery AS words
),
semantic AS (
    SELECT id, similarity, row_number() OVER (ORDER BY similarity DESC, id) AS rank
    FROM (
        SELECT id, 1 - (embedding <=> %(vector)s::vector) AS similarity
        FROM (
            SELECT id, embedding FROM chunks
            WHERE embedding_model = %(model)s AND NOT quarantined OFFSET 0
        ) c
        WHERE %(vector)s::text IS NOT NULL
        ORDER BY similarity DESC, id
        LIMIT %(candidates)s
    ) nearest
    WHERE similarity >= %(min_similarity)s
),
lexical AS (
    SELECT id, row_number() OVER (ORDER BY score DESC, id) AS rank
    FROM (
        SELECT c.id, ts_rank_cd(c.tsv, q.words) AS score
        FROM chunks c, q
        WHERE c.tsv @@ q.words AND NOT c.quarantined
        ORDER BY score DESC, c.id
        LIMIT %(candidates)s
    ) best
)
SELECT c.id AS chunk_id, d.id AS document_id, d.name AS document, d.title, c.heading, c.page,
       c.content, s.similarity,
       coalesce(1.0 / (60 + s.rank), 0)::float8 + coalesce(1.0 / (60 + l.rank), 0)::float8 AS score
FROM semantic s
FULL JOIN lexical l USING (id)
JOIN chunks c USING (id)
JOIN documents d ON d.id = c.document_id
ORDER BY (least(s.rank, l.rank) <= %(limit)s / 3) DESC, score DESC, c.id
LIMIT %(limit)s
"""


class Passage(BaseModel):
    chunk_id: int
    document_id: UUID
    document: str
    title: str
    heading: str
    page: int | None
    content: str
    # None when only the word search found it.
    similarity: float | None
    score: float


class Search:
    def __init__(
        self, pool: Pool, embedder: Embedder, *, candidates: int, min_similarity: float
    ) -> None:
        self._pool = pool
        self._embedder = embedder
        self._candidates = candidates
        self._min_similarity = min_similarity

    async def find(self, query: str, limit: int, *, mode: Mode = "hybrid") -> list[Passage]:
        """`mode` turns one of the two searches off, to measure what each is worth."""
        vector: list[float] | None = None
        try:
            if mode != "words":
                [vector] = await self._embedder.embed([query])
        except Exception:
            # Word search alone is worse, but far better than no support at all.
            log.exception("embedding failed, using word search only")
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=class_row(Passage))
            await cur.execute(
                _SQL,
                {
                    "query": "" if mode == "vectors" else query,
                    "vector": None if vector is None else str(vector),
                    "model": self._embedder.model,
                    "candidates": self._candidates,
                    "min_similarity": self._min_similarity,
                    "limit": limit,
                },
            )
            return await cur.fetchall()
