"""Answers a question from the documents, or honestly declines to.

The model is asked to cite, but not trusted to: a citation counts only if it
points to a passage the model was given, an answer without a single valid
citation is replaced by a refusal, and so is one that its sources do not support.
"""

import re
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from groundline.models import NO_ANSWER, AnswerModel, Finish
from groundline.search import Passage, Search
from groundline.verification import Verifier

type Reason = Literal[
    "no_sources", "model_declined", "no_citations", "unsupported", "too_many_steps"
]

_REFUSAL_EN = "I could not find an answer to this in our documentation."
_REFUSAL_RU = "Я не нашёл ответа на этот вопрос в нашей документации."


class Citation(BaseModel):
    """`number` is what the text refers to as [number]."""

    number: int
    kind: Literal["document", "tool"] = "document"
    # None for the result of a tool; `document` is then the tool's name.
    document_id: UUID | None
    document: str
    title: str
    heading: str
    page: int | None
    quote: str


class Answer(BaseModel):
    answered: bool
    text: str
    # Why there is no answer; None when there is one.
    reason: Reason | None = None
    citations: list[Citation] = []
    # The model stopped before finishing.
    truncated: bool = False
    input_tokens: int | None = None
    output_tokens: int | None = None


class Delta(BaseModel):
    text: str


class CitationFilter:
    """Removes citations of passages that do not exist from a stream of text.

    Text that may still turn out to be a citation is held back until it is
    clear, so a reader never sees a marker that is taken away later.
    """

    _MARKER = re.compile(r"([ \t]*)\[\s*(\d{1,4}(?:\s*,\s*\d{1,4})*)\s*\]")
    _UNFINISHED = re.compile(r"[ \t]*(?:\[[\d,\s]{0,40})?\Z")

    def __init__(self, count: int) -> None:
        self._count = count
        self._held = ""
        self.used: set[int] = set()

    def feed(self, text: str) -> str:
        text = self._held + text
        found = self._UNFINISHED.search(text)
        cut = found.start() if found else len(text)
        self._held = text[cut:]
        return self._MARKER.sub(self._check, text[:cut])

    def finish(self) -> str:
        rest, self._held = self._held, ""
        return self._MARKER.sub(self._check, rest).rstrip()

    def _check(self, match: re.Match[str]) -> str:
        numbers = dict.fromkeys(int(n) for n in match[2].split(","))
        valid = [n for n in numbers if 1 <= n <= self._count]
        self.used.update(valid)
        return match[1] + "".join(f"[{n}]" for n in valid) if valid else ""


class Answerer:
    def __init__(
        self, search: Search, model: AnswerModel, verifier: Verifier | None, *, passages: int
    ) -> None:
        self._search = search
        self._model = model
        self._verifier = verifier
        self._passages = passages

    async def stream(self, question: str) -> AsyncGenerator[Delta | Answer]:
        """Yield the text as it is written, then one final `Answer`.

        The final answer is the one that counts: when the finished text turns
        out to be unsupported it carries a refusal, to be shown instead.
        """
        passages = await self._search.find(question, self._passages)
        if not passages:  # nothing to answer from, so do not pay for a model
            yield refuse(question, "no_sources")
            return

        citations = CitationFilter(len(passages))
        finish = Finish()
        raw = text = ""
        started = False
        async with aclosing(self._model.stream(question, passages)) as parts:
            async for part in parts:
                if isinstance(part, Finish):
                    finish = part
                    continue
                raw += part
                clean = citations.feed(part)
                text += clean
                if started:
                    if clean:
                        yield Delta(text=clean)
                elif not NO_ANSWER.startswith(raw.strip()[: len(NO_ANSWER)]):
                    # Certainly not a refusal: release what was held back.
                    text = text.lstrip()
                    if text:
                        started = True
                        yield Delta(text=text)
        tail = citations.finish()
        if tail and started:
            yield Delta(text=tail)
        sources = [cite(n, p) for n, p in enumerate(passages, start=1)]
        yield await judge(
            question, text + tail, raw, citations.used, sources, finish, self._verifier
        )

    async def answer(self, question: str) -> Answer:
        async with aclosing(self.stream(question)) as events:
            async for event in events:
                if isinstance(event, Answer):
                    return event
        raise RuntimeError("the stream ended without an answer")


async def judge(
    question: str,
    text: str,
    raw: str,
    used: set[int],
    sources: list[Citation],
    finish: Finish,
    verifier: Verifier | None,
) -> Answer:
    """The last word on a finished text: an answer with its citations, or a refusal."""
    text = text.strip()
    citations = [s for s in sources if s.number in used]
    reason: Reason | None = None
    if not text or NO_ANSWER in raw:
        reason = "model_declined"
    elif not citations:
        reason = "no_citations"
    elif verifier and not await verifier.supports(
        question, text, [f"{c.title} › {c.heading}\n{c.quote}" for c in citations]
    ):
        reason = "unsupported"
    if reason:
        return refuse(question, reason, finish)
    return Answer(
        answered=True,
        text=text,
        citations=citations,
        truncated=finish.truncated,
        input_tokens=finish.input_tokens,
        output_tokens=finish.output_tokens,
    )


def is_russian(text: str) -> bool:
    return re.search(r"[а-яё]", text, re.IGNORECASE) is not None


def refuse(question: str, reason: Reason, finish: Finish | None = None) -> Answer:
    finish = finish or Finish()
    return Answer(
        answered=False,
        text=_REFUSAL_RU if is_russian(question) else _REFUSAL_EN,
        reason=reason,
        input_tokens=finish.input_tokens,
        output_tokens=finish.output_tokens,
    )


def cite(number: int, p: Passage) -> Citation:
    return Citation(
        number=number,
        document_id=p.document_id,
        document=p.document,
        title=p.title,
        heading=p.heading,
        page=p.page,
        quote=p.content,
    )
