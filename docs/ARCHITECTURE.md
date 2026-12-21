# Architecture

```
            upload                         claim, lease
  client ───────────▶ API ──▶ PostgreSQL ◀────────────── worker ──▶ embedding API
            ask        │      documents = queue            │
         ◀──────────   │      chunks: vector + tsvector    └─ child process: parse file
          deltas,      │
          answer       ├──▶ embedding API      (question → vector)
                       └──▶ chat API           (passages → text)
```

The API and the worker are the same image with different commands. PostgreSQL is the only
stateful part.

| Module | Role |
|---|---|
| `api` | HTTP endpoints, authentication, limits, server-sent events |
| `answers` | Citation checks and refusals |
| `models` | The prompt; OpenAI-compatible and offline answer models |
| `search` | Hybrid retrieval in one SQL query |
| `documents` | Documents, chunks and the indexing queue |
| `worker` | extract → chunk → embed → store |
| `extract`, `chunking` | Files to sections, sections to chunks |
| `embeddings` | OpenAI-compatible and offline embeddings |

## Decisions

**The code decides whether there is an answer.** The prompt asks the model to cite and to decline,
but three checks do not depend on it. No passages found: refuse without calling the model. The
model declines: replace its marker with a readable refusal. No valid citation in the text: refuse.
The checks do not judge whether a cited passage really supports the sentence.

**A stream ends with the authoritative answer.** Text is sent as it is written, but whether it is
supported is known only at the end. The last event carries the final text, and clients must replace
what they have shown with it. Two things are never shown even for a moment: the refusal marker and
citations of passages that do not exist. Text that may still become one of them is held back.

**The documents table is the queue.** With a separate broker an upload can be stored and its job
lost, or the other way round. Here it is one row and one transaction. Workers claim rows with
`FOR UPDATE SKIP LOCKED` and a lease; if a worker dies, the lease runs out and another one takes
over. Every result is stored only if the version and attempt number still match, so a slow worker
cannot overwrite a newer upload. At this volume a broker would add a failure mode and no benefit.

**Rank fusion, with reserved places.** Vector and word search are merged by position (RRF,
k = 60). Fusion alone has a flaw that testing with real models exposed: for an English question
about a Russian document the right passage was first by meaning and eighth after fusion, behind
passages that merely shared "order" and "pay". The best third of each list therefore always gets
a place.

**Word search uses OR and the `russian` configuration.** Questions are sentences, and requiring
every word would find nothing. PostgreSQL's `russian` configuration stems Latin words as English,
so one column serves both languages. `ё` is folded to `е`.

**Exact vector search, no HNSW index.** A support knowledge base has thousands of chunks, not
millions. Scanning 20,000 vectors of 1024 dimensions took about 80 ms on a desktop PC, always finds
the true nearest passages, and works for any embedding size. Each vector names its model, and
vectors of different models are never compared. The scan grows with the number of chunks, so a much
larger base would need an index.

**Chunks follow the document.** A chunk never crosses a heading or a page, so a citation can name
it. Long tables are split by rows with the header repeated. The title and heading path are embedded
together with the text, because "3 to 5 business days" alone matches nothing.

**Files are parsed in a child process.** A PDF can be crafted to hang a parser or eat memory. The
child has a time limit and, on Linux, a memory limit; the worker reports the file as unreadable
and goes on.

**No agent framework.** There is one prompt and one model call. The interface to the model is a
single method, which keeps the pipeline testable without a network.

## Security notes

- Text from documents is put between `<source>` tags, and tags inside it are defused. This makes
  prompt injection harder, not impossible. The model has no tools, so the worst outcome today is a
  wrong answer.
- Errors shown to clients and stored on documents never contain internal details; logs do.
- One deployment serves one company. There is no tenant isolation, and one token guards all of `/v1`.
- There is no rate limit yet. Until there is one, set a budget on the model key, for example in
  Switchyard.
