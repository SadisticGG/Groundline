-- People who answer customers. An `approver` may also decide about actions.
CREATE TABLE operators (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    login         text NOT NULL UNIQUE,
    -- Customers see it next to the messages.
    name          text NOT NULL,
    role          text NOT NULL CHECK (role IN ('agent', 'approver')),
    password_hash text NOT NULL,
    disabled      boolean NOT NULL DEFAULT false,
    created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE operator_sessions (
    token_hash  bytea PRIMARY KEY,
    operator_id uuid NOT NULL REFERENCES operators ON DELETE CASCADE,
    expires_at  timestamptz NOT NULL
);

-- Who answers: the assistant, nobody yet (a person was asked for), or an
-- operator. The row is also the job of answering, like a document is the job
-- of indexing it: due when reply_after has passed.
ALTER TABLE conversations
    DROP COLUMN busy_until,
    ADD COLUMN channel     text NOT NULL DEFAULT 'api'
                           CHECK (channel IN ('api', 'web', 'telegram')),
    -- What a customer's browser proves itself with.
    ADD COLUMN token_hash  bytea UNIQUE,
    ADD COLUMN state       text NOT NULL DEFAULT 'bot'
                           CHECK (state IN ('bot', 'waiting', 'human')),
    ADD COLUMN operator_id uuid REFERENCES operators,
    -- The last customer message that has had its reply.
    ADD COLUMN answered_id bigint NOT NULL DEFAULT 0,
    ADD COLUMN reply_after timestamptz,
    -- Grows with every attempt: only the newest one may write its reply.
    ADD COLUMN claims      integer NOT NULL DEFAULT 0,
    ADD COLUMN failures    integer NOT NULL DEFAULT 0,
    ADD COLUMN updated_at  timestamptz NOT NULL DEFAULT now(),
    ADD CHECK ((state = 'human') = (operator_id IS NOT NULL)),
    ADD CHECK (state = 'bot' OR reply_after IS NULL);

CREATE INDEX conversations_queue ON conversations (reply_after) WHERE reply_after IS NOT NULL;
CREATE INDEX conversations_recent ON conversations (updated_at DESC);

ALTER TABLE messages
    DROP CONSTRAINT messages_role_check,
    ADD CONSTRAINT messages_role_check CHECK (role IN ('customer', 'assistant', 'operator')),
    ADD COLUMN operator_id uuid REFERENCES operators,
    -- Chosen by the sender: the same message sent twice is stored once.
    ADD COLUMN key text,
    ADD CHECK ((role = 'operator') = (operator_id IS NOT NULL)),
    ADD UNIQUE (conversation_id, key);

-- Whoever waits for news of a conversation is told, whatever changed it.
CREATE FUNCTION conversation_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_TABLE_NAME = 'conversations' THEN
        PERFORM pg_notify('groundline', NEW.id::text);
    ELSE
        PERFORM pg_notify('groundline', NEW.conversation_id::text);
    END IF;
    RETURN NULL;
END $$;

CREATE TRIGGER conversations_changed AFTER INSERT OR UPDATE ON conversations
    FOR EACH ROW EXECUTE FUNCTION conversation_changed();
CREATE TRIGGER messages_changed AFTER INSERT ON messages
    FOR EACH ROW EXECUTE FUNCTION conversation_changed();
CREATE TRIGGER actions_changed AFTER INSERT OR UPDATE ON actions
    FOR EACH ROW EXECUTE FUNCTION conversation_changed();

CREATE TABLE telegram_chats (
    chat_id         bigint PRIMARY KEY,
    conversation_id uuid NOT NULL REFERENCES conversations,
    -- The last message that was sent to the chat.
    delivered_id    bigint NOT NULL DEFAULT 0,
    -- Set while Telegram refuses, e.g. asks to slow down.
    send_after      timestamptz NOT NULL DEFAULT now(),
    failures        integer NOT NULL DEFAULT 0
);

CREATE INDEX telegram_chats_conversation ON telegram_chats (conversation_id);

-- One-time codes that connect a chat to a customer of the shop.
CREATE TABLE telegram_links (
    code_hash   bytea PRIMARY KEY,
    customer_id text NOT NULL,
    expires_at  timestamptz NOT NULL
);

CREATE TABLE telegram_offset (
    one    boolean PRIMARY KEY DEFAULT true CHECK (one),
    offset_id bigint NOT NULL
);

-- Counters may be lost in a crash; nothing depends on them but patience.
CREATE UNLOGGED TABLE rate_limits (
    key        text NOT NULL,
    window_end timestamptz NOT NULL,
    count      integer NOT NULL,
    PRIMARY KEY (key)
);
