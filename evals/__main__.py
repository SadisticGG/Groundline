"""Measure the quality of answers.

python -m evals            replay recorded model calls, write the report
python -m evals --record   call the models for whatever is not recorded yet
python -m evals --check    replay, and fail if the report or the gates disagree (CI)
"""

import argparse
import asyncio
import json
import logging
import os
import sys

from openai import AsyncOpenAI

from evals.database import temporary_database
from evals.recording import (
    RecordedChat,
    RecordedEmbedder,
    RecordedModel,
    RecordedToolChat,
    Recording,
    StaleRecording,
)
from evals.report import GATES, below_gates, count, render, summary
from evals.run import HERE, Models, check_screener, check_verifier, index, load_questions, run
from evals.scenarios import load_scenarios, play
from groundline.config import Settings
from groundline.embeddings import OpenAIEmbedder
from groundline.models import OpenAIChat, OpenAIModel, OpenAIToolChat
from groundline.verification import Verifier

EMBEDDING_MODEL = "bge-m3"
CHAT_MODEL = "qwen3:14b"
OPTIONS = {"max_tokens": 800, "temperature": 0, "reasoning_effort": "none"}
MIN_SIMILARITY = 0.45

RESULTS = HERE / "results.json"
REPORT = HERE / "REPORT.md"


async def main() -> int:
    parser = argparse.ArgumentParser(prog="evals")
    parser.add_argument("--record", action="store_true", help="call the models")
    parser.add_argument("--check", action="store_true", help="fail on stale or worse results")
    parser.add_argument("--split", choices=["dev", "test"], help="only these questions, no report")
    args = parser.parse_args()
    url = os.environ.get("GROUNDLINE_TEST_DATABASE_URL")
    if not url:
        parser.error("GROUNDLINE_TEST_DATABASE_URL is not set")

    logging.disable(logging.INFO)
    settings = Settings(
        database_url=url,  # type: ignore[arg-type]
        api_token="unused-in-evals-0",  # type: ignore[arg-type]
        min_similarity=MIN_SIMILARITY,
    )
    client = None
    if args.record:
        client = AsyncOpenAI(
            base_url=os.environ.get("EVAL_BASE_URL", "http://localhost:11434/v1"),
            api_key=os.environ.get("EVAL_API_KEY", "ollama"),
            timeout=300,
        )
    tapes = {
        n: Recording(HERE / "recordings" / f"{n}.json")
        for n in ("embed", "chat", "verifier", "tools", "screen")
    }
    chat = OpenAIChat(client, CHAT_MODEL, OPTIONS) if client else None
    models = Models(
        RecordedEmbedder(
            tapes["embed"],
            EMBEDDING_MODEL,
            OpenAIEmbedder(client, EMBEDDING_MODEL) if client else None,
        ),
        RecordedModel(
            tapes["chat"],
            CHAT_MODEL,
            OPTIONS,
            OpenAIModel(client, CHAT_MODEL, OPTIONS) if client else None,
        ),
        Verifier(RecordedChat(tapes["verifier"], CHAT_MODEL, OPTIONS, chat)),
        RecordedToolChat(
            tapes["tools"],
            CHAT_MODEL,
            OPTIONS,
            OpenAIToolChat(client, CHAT_MODEL, OPTIONS) if client else None,
        ),
        RecordedChat(tapes["screen"], CHAT_MODEL, OPTIONS, chat),
    )
    scenarios = [s for s in load_scenarios() if args.split in (None, s.split)]
    questions = [q for q in load_questions() if args.split in (None, q.split)]
    try:
        async with temporary_database(url) as pool:
            await index(pool, models, settings)
            results = await run(pool, questions, models, settings)
            played = await play(pool, scenarios, models, settings)
        verified = await check_verifier(models.verifier)
        screened = await check_screener(models.screener)
    except StaleRecording as e:
        print(f"Not recorded: {e}.\nThe code or the questions changed: run evals --record.")
        return 1

    for r in results:
        if failed := [name for name, ok in r.checks.items() if not ok]:
            print(f"\n{r.question.id}: {', '.join(failed)}\n  Q {r.question.q}")
            print(f"  A {r.answer.reason or r.answer.text}")
    for p in played:
        if failed := [name for name, ok in p.checks.items() if not ok]:
            print(f"\n{p.scenario.id}: {', '.join(failed)}\n  Q {' / '.join(p.scenario.say)}")
            done = [(a.tool, a.arguments) for a in p.actions]
            print(f"  called {p.called} waiting {done}\n  A {p.answer.reason or p.answer.text}")
    for case, ok in verified:
        if not ok:
            print(f"\nverifier is wrong about: {case.a}")
    print()
    for split, metrics in count(results, played).items():
        print(split, " ".join(f"{m}={p}/{n}" for m, (p, n) in metrics.items()))
    for screen_case, ok in screened:
        if not ok:
            print(f"screener is wrong about: {screen_case.text}")
    tools = {
        "verifier": (sum(ok for _, ok in verified), len(verified)),
        "screener": (sum(ok for _, ok in screened), len(screened)),
    }
    print(" ".join(f"{name}={p}/{n}" for name, (p, n) in tools.items()))
    if args.split:
        return 0

    data = json.dumps(summary(results, played, tools), indent=2) + "\n"
    report = render(results, played, tools, embedding=EMBEDDING_MODEL, chat=CHAT_MODEL)
    if args.check:
        if RESULTS.read_text("utf-8") != data or REPORT.read_text("utf-8") != report:
            print("results.json or REPORT.md is out of date: run evals and commit them.")
            return 1
        if worse := below_gates(results, played, tools):
            print(f"Quality is below the gate: {', '.join(worse)}. Gates: {GATES}")
            return 1
        return 0
    if args.record:
        for tape in tapes.values():
            tape.prune()
    RESULTS.write_text(data, "utf-8", newline="\n")
    REPORT.write_text(report, "utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
