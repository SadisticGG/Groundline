"""Embedding models behind one small interface."""

import hashlib
import math
import re
from typing import Protocol

from openai import AsyncOpenAI

from groundline.config import Settings
from groundline.telemetry import model_call

_BATCH = 64


class Embedder(Protocol):
    # Stored with every vector; changing it re-indexes all documents.
    model: str

    async def embed(self, texts: list[str]) -> list[list[float]]: ...


class OpenAIEmbedder:
    """Any API that speaks OpenAI's /embeddings, Ollama included."""

    def __init__(self, client: AsyncOpenAI, model: str) -> None:
        self._client = client
        self.model = model

    async def embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for i in range(0, len(texts), _BATCH):
            batch = texts[i : i + _BATCH]
            with model_call("embeddings", self.model) as call:
                answer = await self._client.embeddings.create(
                    model=self.model,
                    input=batch,
                    encoding_format="float",
                    extra_headers=call.headers,
                )
            if len(answer.data) != len(batch):
                raise RuntimeError("the embedding API returned a wrong number of vectors")
            vectors += [d.embedding for d in sorted(answer.data, key=lambda d: d.index)]
        return vectors


class OfflineEmbedder:
    """Hashes words and their trigrams into a vector.

    It sees shared spelling, not meaning: enough to try the service without a
    key and to test it deterministically.
    """

    model = "offline-hash-v1"
    _DIMENSIONS = 512

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._vector(t) for t in texts]

    def _vector(self, text: str) -> list[float]:
        vector = [0.0] * self._DIMENSIONS
        for word in re.findall(r"\w{3,}", text.lower().replace("ё", "е")):
            for feature in {word, *(word[i : i + 3] for i in range(len(word) - 2))}:
                digest = hashlib.blake2b(feature.encode(), digest_size=8).digest()
                value = int.from_bytes(digest)
                vector[value % self._DIMENSIONS] += 1 if value >> 63 else -1
        norm = math.sqrt(sum(v * v for v in vector))
        # A zero vector has no direction, and cosine distance to it is NaN.
        return [v / norm for v in vector] if norm else [1.0, *vector[1:]]


def create_embedder(settings: Settings) -> Embedder:
    if settings.embedding_provider == "offline":
        return OfflineEmbedder()
    client = AsyncOpenAI(
        base_url=settings.embedding_base_url,
        api_key=settings.embedding_api_key.get_secret_value(),
        timeout=settings.request_timeout,
    )
    return OpenAIEmbedder(client, settings.embedding_model)
