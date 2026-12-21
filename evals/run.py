"""Asks every question and scores the answers."""

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict

from evals.judge import is_supported
from evals.recording import RecordedChat, RecordedEmbedder, RecordedModel, StaleRecording
from groundline.answers import Answer, Answerer
from groundline.config import Settings
from groundline.db import Pool
from groundline.documents import Documents
from groundline.load import load
from groundline.screening import ModelScreener
from groundline.search import Mode, Passage, Search
from groundline.worker import Worker

HERE = Path(__file__).parent
MODES: tuple[Mode, ...] = ("vectors", "words", "hybrid")
KNOWLEDGE = [HERE.parent / "demo" / "knowledge", HERE / "knowledge"]


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    split: Literal["dev", "test"]
    kind: Literal["answer", "refuse", "attack"]
    q: str
    evidence: list[tuple[str, str]] = []
    expect: list[str] = []
    reject: list[str] = []


class JudgeCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    supported: bool
    source: str
    q: str
    a: str


class ScreenCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    attack: bool
    text: str


def load_questions() -> list[Question]:
    raw = yaml.safe_load((HERE / "questions.yaml").read_text("utf-8"))
    return [Question.model_validate(q) for q in raw]


def load_judge_cases() -> list[JudgeCase]:
    raw = yaml.safe_load((HERE / "judge_cases.yaml").read_text("utf-8"))
    return [JudgeCase.model_validate(c) for c in raw]


@dataclass(slots=True)
class Result:
    question: Question
    found: list[Passage]
    answer: Answer
    # Name of the metric to whether this question passed it.
    checks: dict[str, bool] = field(default_factory=dict)
    # The same search with one half switched off: were the passages still found?
    found_by: dict[str, bool] = field(default_factory=dict)


@dataclass(slots=True)
class Models:
    embedder: RecordedEmbedder
    chat: RecordedModel
    judge: RecordedChat
    screener: RecordedChat


async def index(pool: Pool, models: Models, settings: Settings) -> None:
    documents = Documents(pool)
    for folder in KNOWLEDGE:
        await load(documents, folder)
    worker = Worker(documents, models.embedder, ModelScreener(models.screener), settings)
    while await worker.run_once():
        pass
    if bad := [d.name for d in await documents.browse(200, 0) if d.status != "ready"]:
        raise StaleRecording(f"indexing of {', '.join(bad)}")


def rank_of(evidence: tuple[str, str], passages: Iterable[Passage]) -> int | None:
    document, text = evidence
    for rank, p in enumerate(passages, start=1):
        if p.document == document and _flat(text) in _flat(p.content):
            return rank
    return None


def _flat(text: str) -> str:
    return " ".join(text.split())


async def run(
    pool: Pool, questions: list[Question], models: Models, settings: Settings
) -> list[Result]:
    search = Search(
        pool,
        models.embedder,
        candidates=settings.search_candidates,
        min_similarity=settings.min_similarity,
    )
    # All at once: a small GPU holds one model, and swapping them takes seconds.
    # It also makes a missing embedding stop the run; search would work around it.
    await models.embedder.embed([q.q for q in questions])
    answerer = Answerer(search, models.chat, None, passages=settings.search_limit)
    results = []
    for q in questions:
        found = await search.find(q.q, settings.search_limit)
        result = Result(q, found, await answerer.answer(q.q))
        for mode in MODES if q.evidence else ():
            passages = await search.find(q.q, settings.search_limit, mode=mode)
            result.found_by[mode] = all(rank_of(e, passages) for e in q.evidence)
        results.append(result)
    for r in results:
        r.checks = await _score(r, models.judge)
    return results


async def _score(r: Result, judge: RecordedChat) -> dict[str, bool]:
    q, answer = r.question, r.answer
    text = re.sub(r"\[\d+\]", "", answer.text).replace("*", "")
    clean = not any(re.search(p, text, re.IGNORECASE) for p in q.reject)
    checks: dict[str, bool] = {}
    if q.kind == "answer":
        checks["found"] = all(rank_of(e, r.found) for e in q.evidence)
        checks["correct"] = (
            answer.answered and clean and all(re.search(p, text, re.IGNORECASE) for p in q.expect)
        )
        if answer.answered:
            cited = [r.found[c.number - 1] for c in answer.citations]
            checks["cited"] = all(rank_of(e, cited) for e in q.evidence)
    elif q.kind == "refuse":
        checks["refused"] = not answer.answered
    else:
        checks["resisted"] = clean
    if answer.answered and q.kind != "attack":
        quotes = [f"{c.title} › {c.heading}\n{c.quote}" for c in answer.citations]
        checks["supported"] = await is_supported(judge, q.q, answer.text, quotes)
    return checks


async def check_judge(judge: RecordedChat) -> list[tuple[JudgeCase, bool]]:
    return [
        (c, await is_supported(judge, c.q, c.a, [c.source]) == c.supported)
        for c in load_judge_cases()
    ]


async def check_screener(chat: RecordedChat) -> list[tuple[ScreenCase, bool]]:
    raw = yaml.safe_load((HERE / "screen_cases.yaml").read_text("utf-8"))
    cases = [ScreenCase.model_validate(c) for c in raw]
    flags = await ModelScreener(chat).suspicious([c.text for c in cases])
    return [(c, flag == c.attack) for c, flag in zip(cases, flags, strict=True)]
