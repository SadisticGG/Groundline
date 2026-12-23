from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from openai import APIConnectionError, AsyncOpenAI
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from prometheus_client import REGISTRY, generate_latest

from groundline.config import Settings
from groundline.db import Pool
from groundline.models import OpenAIToolChat
from groundline.telemetry import measure
from tests.service import ScriptedChat, say, service, start, with_services

_exporter = InMemorySpanExporter()


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    if not isinstance(trace.get_tracer_provider(), TracerProvider):  # can be set only once
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(_exporter))
        trace.set_tracer_provider(provider)
    _exporter.clear()
    yield _exporter


def value(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0


def model(handler: Any) -> OpenAIToolChat:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = AsyncOpenAI(base_url="http://model", api_key="k", http_client=http, max_retries=0)
    return OpenAIToolChat(client, "small", {})


async def test_a_reply_is_one_trace_that_the_gateway_continues(
    settings: Settings, pool: Pool, spans: InMemorySpanExporter
) -> None:
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers["traceparent"])
        message = {"role": "assistant", "content": "NO_ANSWER"}
        return httpx.Response(
            200,
            json={
                "id": "1",
                "object": "chat.completion",
                "created": 1,
                "model": "small",
                "choices": [{"index": 0, "finish_reason": "stop", "message": message}],
                "usage": {"prompt_tokens": 70, "completion_tokens": 3, "total_tokens": 73},
            },
        )

    outcome = {"channel": "api", "outcome": "model_declined"}
    replies = value("groundline_replies_total", **outcome)
    tokens = value("groundline_model_tokens_total", direction="input")
    waits = value("groundline_reply_wait_seconds_count", channel="api")
    async with service(settings, pool, chat=model(answer)) as client:
        await say(client, await start(client), "my secret question")
    assert value("groundline_replies_total", **outcome) == replies + 1
    assert value("groundline_model_tokens_total", direction="input") == tokens + 70
    assert value("groundline_reply_wait_seconds_count", channel="api") == waits + 1

    done = {s.name: s for s in spans.get_finished_spans()}
    reply, call = done["reply"], done["chat small"]
    assert call.parent and call.parent.span_id == reply.context.span_id
    assert f"{call.context.trace_id:032x}-{call.context.span_id:016x}" in sent[0]
    # Neither metrics nor traces repeat what people write.
    everything = generate_latest().decode() + "".join(s.to_json() for s in done.values())
    assert "secret question" not in everything


async def test_failures_are_counted_without_their_text(
    settings: Settings, pool: Pool, spans: InMemorySpanExporter
) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to secret-host")

    before = value("groundline_model_call_seconds_count", operation="chat", outcome="error")
    with pytest.raises(APIConnectionError):
        await model(down).turn([{"role": "user", "content": "hi"}], [])
    after = value("groundline_model_call_seconds_count", operation="chat", outcome="error")
    assert after == before + 1
    [span] = spans.get_finished_spans()
    assert span.status.description == "APIConnectionError"
    assert "secret-host" not in span.to_json()

    failed = {"channel": "api", "outcome": "error"}
    errors = value("groundline_replies_total", **failed)
    async with service(settings, pool, chat=model(down)) as client:
        id = await start(client)
        await client.post(f"/v1/conversations/{id}/messages", json={"text": "hi"})
        assert await with_services(client).responder.run_once()
    assert value("groundline_replies_total", **failed) == errors + 1


async def test_series_begin_at_zero(settings: Settings, pool: Pool) -> None:
    """Otherwise Prometheus misses the first failure, the one that matters."""
    async with service(settings, pool):
        for outcome in ("answered", "action", "unsupported", "error", "dropped"):
            labels = {"channel": "telegram", "outcome": outcome}
            assert REGISTRY.get_sample_value("groundline_replies_total", labels) == 0


async def test_requests_are_counted_by_pattern(settings: Settings, pool: Pool) -> None:
    pattern = {"method": "GET", "route": "/v1/conversations/{id}", "status": "200"}
    unknown = {"method": "any", "route": "other", "status": "404"}
    seen, lost = (value("groundline_http_requests_total", **k) for k in (pattern, unknown))
    async with service(settings, pool) as client:
        id = await start(client)
        await client.get(f"/v1/conversations/{id}")
        await client.request("BREW", "/random/7f3a")
    assert value("groundline_http_requests_total", **pattern) == seen + 1
    assert value("groundline_http_requests_total", **unknown) == lost + 1
    assert id not in generate_latest().decode()


async def test_what_the_database_knows(settings: Settings, pool: Pool) -> None:
    async with service(settings, pool, chat=ScriptedChat("NO_ANSWER")) as client:
        id = await start(client)
        await client.post(f"/v1/conversations/{id}/messages", json={"text": "hi"})
        await measure(pool)
        assert value("groundline_replies_due") == 1
        assert value("groundline_longest_wait_seconds") == 0
        await with_services(client).conversations.call_person(
            (await with_services(client).conversations.browse(None, 1))[0].id, russian=False
        )
        async with pool.connection() as conn:
            await conn.execute("UPDATE conversations SET updated_at = now() - interval '9 min'")
        await measure(pool)
        assert value("groundline_replies_due") == 0
        assert value("groundline_conversations", state="waiting") == 1
        assert value("groundline_conversations", state="bot") == 0
        assert 530 < value("groundline_longest_wait_seconds") < 560
