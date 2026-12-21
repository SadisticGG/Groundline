CREATE EXTENSION IF NOT EXISTS vector;

-- A document is also its own indexing job: status, attempts and run_after are
-- the queue. An upload and its job can therefore never disagree.
CREATE TABLE documents (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name         text NOT NULL UNIQUE,
    kind         text NOT NULL CHECK (kind IN ('markdown', 'text', 'pdf')),
    title        text NOT NULL,
    content      bytea NOT NULL,
    sha256       bytea NOT NULL,
    version      integer NOT NULL DEFAULT 1,
    status       text NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'processing', 'ready', 'failed')),
    error        text,
    attempts     integer NOT NULL DEFAULT 0,
    -- pending: not before this time; processing: the worker's lease ends here
    run_after    timestamptz NOT NULL DEFAULT now(),
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX documents_queue ON documents (run_after) WHERE status IN ('pending', 'processing');

CREATE TABLE chunks (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    document_id     uuid NOT NULL REFERENCES documents ON DELETE CASCADE,
    ordinal         integer NOT NULL,
    heading         text NOT NULL,
    page            integer,
    content         text NOT NULL,
    -- Vectors of different models are not comparable, so each names its model.
    embedding_model text NOT NULL,
    embedding       vector NOT NULL,
    tsv             tsvector NOT NULL,
    UNIQUE (document_id, ordinal)
);

CREATE INDEX chunks_tsv ON chunks USING gin (tsv);
