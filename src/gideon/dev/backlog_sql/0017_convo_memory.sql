-- Conversation memory for Elsa / the system bot: per Lark thread, raw messages, tool results, rolling summaries and key facts are archived in the NAS gideon database (same DB as school_content, separate tables).
-- embedding is a unit vector (real[]); cosine is computed in the DB. Rows are never deleted: corrections only mark a fact voided (no longer retrieved).
CREATE TABLE gideon.convo_turn (
    id          bigserial PRIMARY KEY,
    bot         text NOT NULL DEFAULT 'elsa',
    thread_key  text NOT NULL CHECK (btrim(thread_key) <> ''),
    message_id  text NOT NULL CHECK (btrim(message_id) <> ''),
    role        text NOT NULL CHECK (role IN ('user', 'bot')),
    speaker     text NOT NULL DEFAULT '',
    body        text NOT NULL DEFAULT '',
    tools       jsonb NOT NULL DEFAULT '[]'::jsonb,
    fact_ids    bigint[] NOT NULL DEFAULT '{}',
    embedding   real[],
    created     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (thread_key, message_id, role)
);
CREATE INDEX convo_turn_thread_idx ON gideon.convo_turn (thread_key, id);

-- Full text of large tool results lives only here; prompts carry a summary + archive id (tr-<id>).
CREATE TABLE gideon.convo_tool_result (
    id          bigserial PRIMARY KEY,
    thread_key  text NOT NULL,
    message_id  text NOT NULL,
    cap         text NOT NULL DEFAULT '',
    args        text NOT NULL DEFAULT '',
    summary     text NOT NULL DEFAULT '',
    full_text   text NOT NULL DEFAULT '',
    created     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (thread_key, message_id, cap, args)
);

CREATE TABLE gideon.convo_summary (
    thread_key  text PRIMARY KEY CHECK (btrim(thread_key) <> ''),
    summary     text NOT NULL DEFAULT '',
    upto_turn   bigint NOT NULL DEFAULT 0,
    rolled      integer NOT NULL DEFAULT 0,
    updated     timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE gideon.convo_fact (
    id          bigserial PRIMARY KEY,
    bot         text NOT NULL DEFAULT 'elsa',
    thread_key  text NOT NULL,
    owner       text NOT NULL DEFAULT '',
    domain      text NOT NULL DEFAULT '',
    fact        text NOT NULL CHECK (btrim(fact) <> ''),
    fact_hash   text NOT NULL,
    embedding   real[],
    voided      boolean NOT NULL DEFAULT false,
    voided_at   timestamptz,
    void_reason text NOT NULL DEFAULT '',
    created     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (bot, thread_key, fact_hash)
);
CREATE INDEX convo_fact_live_idx ON gideon.convo_fact (bot, owner, domain) WHERE NOT voided;
