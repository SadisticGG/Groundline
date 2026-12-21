CREATE TABLE conversations (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    -- Set by the trusted backend that opened the conversation, never by the
    -- model or the customer. NULL: an anonymous visitor.
    customer_id text,
    -- One reply at a time; the lease ends by itself if the process dies.
    busy_until  timestamptz,
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- An action a model proposed. Like documents, the row is its own job.
--   pending -> approved -> running -> done | failed | unknown
--   pending -> rejected
CREATE TABLE actions (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    conversation_id uuid NOT NULL REFERENCES conversations,
    customer_id     text NOT NULL,
    tool            text NOT NULL,
    arguments       jsonb NOT NULL,
    -- What the operator is shown to decide, fetched by code, not by the model.
    preview         jsonb,
    -- Two open actions with the same subject are one request asked twice.
    subject         text NOT NULL,
    status          text NOT NULL DEFAULT 'pending' CHECK (status IN
                    ('pending', 'approved', 'rejected', 'running', 'done', 'failed', 'unknown')),
    result          jsonb,
    error           text,
    attempts        integer NOT NULL DEFAULT 0,
    run_after       timestamptz NOT NULL DEFAULT now(),
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX actions_open ON actions (customer_id, tool, subject)
    WHERE status IN ('pending', 'approved', 'running', 'unknown');
CREATE INDEX actions_queue ON actions (run_after) WHERE status IN ('approved', 'running');

CREATE TABLE messages (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    conversation_id uuid NOT NULL REFERENCES conversations,
    role            text NOT NULL CHECK (role IN ('customer', 'assistant')),
    text            text NOT NULL,
    citations       jsonb NOT NULL DEFAULT '[]',
    action_id       uuid REFERENCES actions,
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX messages_conversation ON messages (conversation_id, id);

-- Who did what to an action and when. Rows can only be added.
CREATE TABLE action_events (
    id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    action_id uuid NOT NULL REFERENCES actions,
    at        timestamptz NOT NULL DEFAULT now(),
    event     text NOT NULL,
    actor     text NOT NULL,
    detail    jsonb NOT NULL DEFAULT '{}'
);

CREATE INDEX action_events_action ON action_events (action_id, id);

CREATE FUNCTION refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'action_events is append-only';
END $$;

CREATE TRIGGER action_events_append_only
    BEFORE UPDATE OR DELETE OR TRUNCATE ON action_events
    FOR EACH STATEMENT EXECUTE FUNCTION refuse_change();
