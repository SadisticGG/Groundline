"""Model calls saved to files, so that a run can be repeated without the models.

A recording is found by everything that was sent to the model. If the prompt,
the passages or the model change, the old recording no longer matches and the
replay stops: results always belong to the code that is checked out.
"""

import base64
import hashlib
import json
import struct
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

from groundline.embeddings import Embedder
from groundline.models import (
    AnswerModel,
    Chat,
    Finish,
    ToolCall,
    ToolChat,
    Turn,
    build_messages,
)
from groundline.search import Passage


class StaleRecording(Exception):
    """A model call that was never recorded."""


class Recording:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._entries: dict[str, Any] = json.loads(path.read_text("utf-8")) if path.exists() else {}
        self._used: set[str] = set()

    def get(self, key: str) -> Any | None:
        self._used.add(key)
        return self._entries.get(key)

    def put(self, key: str, value: Any) -> None:
        self._entries[key] = value
        self._write(self._entries)  # at once: a run takes minutes and may be interrupted

    def prune(self) -> None:
        """Forget calls that the last full run did not make."""
        self._entries = {k: v for k, v in self._entries.items() if k in self._used}
        self._write(self._entries)

    def _write(self, entries: dict[str, Any]) -> None:
        self._path.parent.mkdir(exist_ok=True)
        text = json.dumps(entries, ensure_ascii=False, indent=0, sort_keys=True)
        self._path.write_text(text + "\n", "utf-8", newline="\n")


def key_of(*parts: Any) -> str:
    text = json.dumps(parts, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:24]


class RecordedEmbedder:
    """Without a live embedder it only replays."""

    def __init__(self, recording: Recording, model: str, live: Embedder | None) -> None:
        self.model = model
        self._recording = recording
        self._live = live

    async def embed(self, texts: list[str]) -> list[list[float]]:
        keys = [key_of(self.model, t) for t in texts]
        saved = {k: self._recording.get(k) for k in keys}
        missing = {k: t for k, t in zip(keys, texts, strict=True) if saved[k] is None}
        if missing:
            if self._live is None:
                raise StaleRecording(f"embedding of {next(iter(missing.values()))[:80]!r}")
            vectors = await self._live.embed(list(missing.values()))
            for key, vector in zip(missing, vectors, strict=True):
                # Half precision is plenty for cosine similarity and 8 times smaller.
                saved[key] = base64.b64encode(struct.pack(f"<{len(vector)}e", *vector)).decode()
                self._recording.put(key, saved[key])
        return [_unpack(str(saved[k])) for k in keys]


def _unpack(text: str) -> list[float]:
    raw = base64.b64decode(text)
    return list(struct.unpack(f"<{len(raw) // 2}e", raw))


class RecordedModel:
    def __init__(
        self, recording: Recording, name: str, options: dict[str, Any], live: AnswerModel | None
    ) -> None:
        self._recording = recording
        self._name = name
        self._options = options
        self._live = live

    async def stream(self, question: str, passages: list[Passage]) -> AsyncGenerator[str | Finish]:
        key = key_of(self._name, self._options, build_messages(question, passages))
        saved = self._recording.get(key)
        if saved is None:
            if self._live is None:
                raise StaleRecording(f"answer to {question!r}")
            text, finish = "", Finish()
            async for part in self._live.stream(question, passages):
                if isinstance(part, Finish):
                    finish = part
                else:
                    text += part
            saved = {
                "question": question,
                "text": text,
                "truncated": finish.truncated,
                "input_tokens": finish.input_tokens,
                "output_tokens": finish.output_tokens,
            }
            self._recording.put(key, saved)
        yield saved["text"]
        yield Finish(saved["truncated"], saved["input_tokens"], saved["output_tokens"])


class RecordedToolChat:
    def __init__(
        self, recording: Recording, name: str, options: dict[str, Any], live: ToolChat | None
    ) -> None:
        self._recording = recording
        self._name = name
        self._options = options
        self._live = live

    async def turn(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Turn:
        key = key_of(self._name, self._options, messages, tools)
        saved = self._recording.get(key)
        if saved is None:
            if self._live is None:
                raise StaleRecording(f"reply to {messages[-1]['content'][-150:]!r}")
            turn = await self._live.turn(messages, tools)
            saved = {
                "text": turn.text,
                "calls": [[c.name, c.arguments] for c in turn.calls],
                "truncated": turn.finish.truncated,
            }
            self._recording.put(key, saved)
        calls = [ToolCall(name, arguments) for name, arguments in saved["calls"]]
        return Turn(saved["text"], calls, Finish(saved["truncated"]))


class RecordedChat:
    """One prompt, one reply: what the verifier and the screener need."""

    def __init__(
        self, recording: Recording, name: str, options: dict[str, Any], live: Chat | None
    ) -> None:
        self._recording = recording
        self._name = name
        self._options = options
        self._live = live

    async def reply(self, prompt: str) -> str:
        key = key_of(self._name, self._options, prompt)
        saved = self._recording.get(key)
        if saved is None:
            if self._live is None:
                raise StaleRecording(f"reply to {prompt[-200:]!r}")
            saved = await self._live.reply(prompt)
            self._recording.put(key, saved)
        return str(saved)
