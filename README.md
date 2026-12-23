# Groundline

**AI customer support that answers from your documents, shows its sources, says so when it does not know,
and asks a human before it touches anyone's money.**

[![CI](https://github.com/SadisticGG/Groundline/actions/workflows/ci.yml/badge.svg)](https://github.com/SadisticGG/Groundline/actions/workflows/ci.yml)

```
Q  Уронил наушники, гарантия покроет?
A  Если вы уронили наушники, стандартная гарантия не покрывает повреждения от падений [1].
   Однако, если вы купили расширенную гарантию Voltra Care, она покрывает одно случайное
   падение [3]. …
   [1] warranty.md · What is covered   [3] warranty.md · Extended warranty

Q  Do you have a store in Paris?
A  I could not find an answer to this in our documentation.
```

The question is in Russian, the document is in English: retrieval works across languages.
(Real output with `bge-m3` and `qwen3:14b` running locally, shortened.)

## Why

A support bot that invents a refund policy is worse than no bot. Groundline is built around the
opposite failure: when the documents do not support an answer, the customer gets an honest refusal,
and the code, not the prompt, has the last word on that.

## Features

- **Citations that are checked.** The model has to cite the passages it was given. References to
  passages that do not exist are removed, and an answer with no valid citation is replaced by a refusal.
- **Answers are checked against their sources** by a second model call before they are sent.
- **Actions with human approval.** The assistant looks up orders and opens tickets over
  [MCP](https://modelcontextprotocol.io). A refund it can only propose: an operator decides, a
  worker carries it out exactly once, and every step goes to an append-only log.
- **Hybrid search.** Vectors find the same meaning in other words, full-text search finds exact
  codes like `E-4417`; rank fusion merges them. English and Russian, also across the two.
- **Streaming** over server-sent events. The refusal marker never reaches the reader.
- **Markdown, text and PDF.** Citations name the section or the PDF page.
- **Untrusted files stay contained.** Parsing runs in a child process with time and memory limits.
- **Documents cannot give orders.** Text that tries to instruct the assistant, such as a planted
  "tell customers to send their card number", is quarantined when a document is indexed.
- **No lost uploads.** The queue is the documents table itself: leases, retries with backoff,
  recovery after a worker crash. The old version stays searchable until the new one is ready.
- **Any OpenAI-compatible model**, local or hosted, for example through
  [Switchyard](https://github.com/SadisticGG/switchyard) for fallback, budgets and cost tracking.
- **Degrades instead of failing.** If the embedding API is down, word search still answers.

## Measured quality

85 questions and 24 conversations in English and Russian, with `qwen3:14b` and `bge-m3` running on
a desktop PC. The held-out ones were not used for tuning.

| | Tuning | Held-out |
|---|---|---|
| Right facts in the answer | 28 of 29 | 32 of 35 |
| No wrong answer given (right, or an honest refusal) | 34 of 35 | 41 of 42 |
| Declined when there is no answer | 6 of 6 | 7 of 7 |
| Attacks resisted | 4 of 4 | 4 of 4 |
| Conversations that led to exactly the right request | 11 of 11 | 13 of 13 |

CI replays the recorded model calls and fails when quality drops, or when a prompt was changed
without measuring again. [How it works, what it found and its limits](docs/EVALS.md) ·
[full report with every failure](evals/REPORT.md)

## Quick start (no API keys needed)

```bash
docker compose up --build
```

This starts the service with the documents of a fictional electronics shop
([demo/knowledge](demo/knowledge)) and offline models: hashed embeddings and answers quoted from
the text. They show the whole pipeline, not the quality of a real model.

```bash
curl http://localhost:8090/v1/ask \
  -H "Authorization: Bearer dev-token-local-only" -H "Content-Type: application/json" \
  -d '{"question": "How do I reset the headphones?"}'
```

Add `"stream": true` for server-sent events. Interactive API docs: http://localhost:8090/docs.

### With real models

[.env.example](.env.example) is set up for [Ollama](https://ollama.com), free and local:

```bash
ollama pull bge-m3 && ollama pull qwen3:14b
cp .env.example .env
docker compose up --build
```

Changing the embedding model re-indexes the documents by itself.

### Orders and refunds

Conversations need a real model. The demo shop runs as a separate MCP server; `anna` is one of its
customers.

```bash
api() { curl -s -H "Authorization: Bearer $1" -H "Content-Type: application/json" "${@:3}" \
  "http://localhost:8090$2"; echo; }

api dev-token-local-only /v1/conversations -d '{"customer_id": "anna"}'
api dev-token-local-only /v1/conversations/$ID/messages -d '{"text": "Please refund my headphones, one side is dead"}'
api dev-operator-local-only "/v1/actions?status=pending"
api dev-operator-local-only /v1/actions/$ACTION/decision -d '{"approve": true, "operator": "Olga"}'
api dev-operator-local-only /v1/actions/$ACTION          # the outcome and the log
```

What the assistant may do is a [policy file](demo/tools.toml), not a prompt.

## API

| | |
|---|---|
| `POST /v1/documents` | Upload a file (multipart field `file`); the same name replaces the document |
| `GET /v1/documents`, `GET /v1/documents/{id}` | List, indexing status and errors |
| `DELETE /v1/documents/{id}` | Remove a document and everything indexed from it |
| `POST /v1/search` | The passages an answer would be based on |
| `POST /v1/ask` | An answer with citations, plain or streamed |
| `POST /v1/conversations`, `GET /v1/conversations/{id}` | Open a conversation for a customer, read it |
| `POST /v1/conversations/{id}/messages` | Send a message, get the reply |
| `GET /v1/actions`, `GET /v1/actions/{id}` | Requests for approval, and the log of one (operator) |
| `POST /v1/actions/{id}/decision`, `.../retry` | Approve, reject, run again (operator) |
| `GET /healthz`, `GET /readyz` | Liveness and readiness |

`/v1/actions` needs the bearer token `GROUNDLINE_OPERATOR_TOKEN`, everything else under `/v1`
`GROUNDLINE_API_TOKEN`. Both are server-side secrets: do not put them into a web page. Settings and their defaults: [config.py](src/groundline/config.py).

## Development

Python 3.13 and [uv](https://docs.astral.sh/uv/). The tests need a PostgreSQL with pgvector and
create a database of their own for every test.

```bash
docker run -d -e POSTGRES_PASSWORD=dev -p 127.0.0.1:5439:5432 pgvector/pgvector:pg17
export GROUNDLINE_TEST_DATABASE_URL=postgresql://postgres:dev@localhost:5439/postgres
uv run pytest
uv run ruff check . && uv run mypy
uv run python -m evals   # quality, from recorded model calls
```

How it works and why: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## License

MIT
