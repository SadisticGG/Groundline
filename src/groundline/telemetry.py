"""Metrics and traces.

Metrics are served on a port of their own (GROUNDLINE_METRICS_PORT), so that
nobody can reach them through the public one. Traces are sent when the
standard OTEL_EXPORTER_OTLP_ENDPOINT is set. Neither contains anything that a
customer, a document or a model wrote.
"""

import os
import time
from collections.abc import Iterator
from contextlib import contextmanager

from opentelemetry import propagate, trace
from opentelemetry.trace import Span, SpanKind, StatusCode, set_span_in_context
from prometheus_client import Counter, Gauge, Histogram, start_http_server
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from groundline import __version__
from groundline.config import Settings
from groundline.db import Pool

_SECONDS = (0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 30, 60, 120, 300)

REPLIES = Counter(
    "groundline_replies", "Replies of the assistant by outcome", ["channel", "outcome"]
)
REPLY_WAIT = Histogram(
    "groundline_reply_wait_seconds",
    "From the customer's message to the stored reply",
    ["channel"],
    buckets=_SECONDS,
)
MODEL_CALLS = Histogram(
    "groundline_model_call_seconds",
    "Calls to language and embedding models",
    ["operation", "outcome"],
    buckets=_SECONDS,
)
TOKENS = Counter("groundline_model_tokens", "Tokens as the model reported them", ["direction"])
TOOL_CALLS = Histogram(
    "groundline_tool_call_seconds",
    "Calls to other systems over MCP",
    ["tool", "outcome"],
    buckets=_SECONDS,
)
INDEXED = Counter("groundline_documents_indexed", "Indexing attempts by outcome", ["outcome"])
DELIVERIES = Counter(
    "groundline_telegram_deliveries", "Messages sent to Telegram by outcome", ["outcome"]
)
REQUESTS = Counter("groundline_http_requests", "HTTP requests", ["method", "route", "status"])

# What the database knows. Measured by the worker only.
CONVERSATIONS = Gauge("groundline_conversations", "Conversations by who answers", ["state"])
LONGEST_WAIT = Gauge(
    "groundline_longest_wait_seconds", "How long the first customer has waited for a person"
)
REPLIES_DUE = Gauge("groundline_replies_due", "Conversations the assistant owes a reply")
ACTIONS = Gauge("groundline_actions", "Actions by status", ["status"])
DOCUMENTS = Gauge("groundline_documents", "Documents by status", ["status"])

# A series that begins at 1 hides its first event from increase(), so it begins at 0.
for _operation in ("chat", "judge", "embeddings"):
    for _outcome in ("ok", "error"):
        MODEL_CALLS.labels(_operation, _outcome)

_tracer = trace.get_tracer("groundline", __version__)


def start_telemetry(settings: Settings, process: str) -> None:
    if settings.metrics_port:
        start_http_server(settings.metrics_port)
    if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        # Imported here: most installations do not send traces.
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        name = {"service.name": f"groundline-{process}", "service.version": __version__}
        provider = TracerProvider(resource=Resource.create(name))
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        trace.set_tracer_provider(provider)


@contextmanager
def span(name: str, **attributes: str | int) -> Iterator[Span]:
    """A step of the work. Of an error only the type is noted: its text may quote a customer."""
    with _tracer.start_as_current_span(
        name,
        attributes={f"groundline.{k}": v for k, v in attributes.items()},
        record_exception=False,
        set_status_on_exception=False,
    ) as current:
        try:
            yield current
        except Exception as e:
            current.set_status(StatusCode.ERROR, type(e).__name__)
            raise


class ModelCall:
    def __init__(self, span: Span) -> None:
        self._span = span
        # Continues the trace in a gateway such as Switchyard.
        self.headers: dict[str, str] = {}
        propagate.inject(self.headers, set_span_in_context(span))

    def used(self, input_tokens: int | None, output_tokens: int | None) -> None:
        for direction, tokens in (("input", input_tokens), ("output", output_tokens)):
            if tokens:
                TOKENS.labels(direction).inc(tokens)
                self._span.set_attribute(f"gen_ai.usage.{direction}_tokens", tokens)


@contextmanager
def model_call(operation: str, model: str) -> Iterator[ModelCall]:
    # Not made the current span: a stream is left and entered again from other contexts.
    current = _tracer.start_span(
        f"{operation} {model}",
        kind=SpanKind.CLIENT,
        attributes={"gen_ai.operation.name": operation, "gen_ai.request.model": model},
    )
    started = time.perf_counter()
    outcome = "ok"
    try:
        yield ModelCall(current)
    except Exception as e:
        outcome = "error"
        current.set_status(StatusCode.ERROR, type(e).__name__)
        raise
    finally:
        MODEL_CALLS.labels(operation, outcome).observe(time.perf_counter() - started)
        current.end()


class CountRequests:
    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        status = 500

        async def note(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self._app(scope, receive, note)
        finally:
            # The pattern, not the path: a label must not take endless values.
            route = getattr(scope.get("route"), "path", None) or "other"
            method = scope["method"] if route != "other" else "any"
            REQUESTS.labels(method, route, status).inc()


async def measure(pool: Pool) -> None:
    async with pool.connection() as conn:

        async def counts(gauge: Gauge, query: str, known: tuple[str, ...]) -> None:
            rows = await (await conn.execute(query)).fetchall()
            found = {r["name"]: r["n"] for r in rows}
            for name in known:  # a state that nobody is in is 0, not missing
                gauge.labels(name).set(found.get(name, 0))

        await counts(
            CONVERSATIONS,
            "SELECT state AS name, count(*) AS n FROM conversations GROUP BY 1",
            ("bot", "waiting", "human"),
        )
        await counts(
            ACTIONS,
            "SELECT status AS name, count(*) AS n FROM actions GROUP BY 1",
            ("pending", "approved", "rejected", "running", "done", "failed", "unknown"),
        )
        await counts(
            DOCUMENTS,
            "SELECT status AS name, count(*) AS n FROM documents GROUP BY 1",
            ("pending", "processing", "ready", "failed"),
        )
        cur = await conn.execute(
            "SELECT count(*) FILTER (WHERE reply_after IS NOT NULL) AS due,"
            " coalesce(extract(epoch FROM now() - min(updated_at)"
            " FILTER (WHERE state = 'waiting')), 0)::float8 AS wait FROM conversations"
        )
        row = await cur.fetchone()
    if row:
        REPLIES_DUE.set(row["due"])
        LONGEST_WAIT.set(row["wait"])
