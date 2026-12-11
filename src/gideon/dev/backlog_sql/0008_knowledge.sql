-- Knowledge cards in the DB (mirrors the backlog DB): one row per card, rev guards against concurrent overwrites,
-- knowledge_ops dedupes by op uid (outbox replay never writes twice). Same gideon DB and connection (backlogdb.py),
-- independent tables, unrelated to gideon.backlog. id = expert || '/' || slug, matching knowledge/<expert>/<slug>.md.
CREATE TABLE gideon.knowledge (
    id          text PRIMARY KEY CHECK (btrim(id) <> ''),
    expert      text NOT NULL CHECK (btrim(expert) <> ''),
    slug        text NOT NULL CHECK (slug ~ '^[a-z0-9][a-z0-9-]{2,60}$'),
    kind        text NOT NULL CHECK (kind IN ('pitfall', 'howto', 'fact', 'decision')),
    title       text NOT NULL CHECK (btrim(title) <> ''),
    summary     text NOT NULL CHECK (btrim(summary) <> ''),
    verified    text NOT NULL CHECK (btrim(verified) <> ''),
    tags        jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(tags) = 'array'),
    body        text NOT NULL DEFAULT '',
    rev         integer NOT NULL DEFAULT 1 CHECK (rev >= 1),
    changed_by  text NOT NULL DEFAULT '',
    changed_at  timestamptz NOT NULL DEFAULT now(),
    CHECK (id = expert || '/' || slug)
);

CREATE INDEX knowledge_expert_idx ON gideon.knowledge (expert);

CREATE TABLE gideon.knowledge_ops (
    uid         text PRIMARY KEY,
    item_id     text NOT NULL REFERENCES gideon.knowledge (id),
    verb        text NOT NULL,
    rev         integer NOT NULL,
    host        text NOT NULL,
    applied_at  timestamptz NOT NULL DEFAULT now()
);

-- One write = one function call = one transaction, same rules as backlog_apply: uid already applied → 'dup';
-- rev mismatch / id already exists → 'conflict:<DB rev>', nothing written; otherwise write the row + record the
-- uid → 'applied:<new rev>'. p_base_rev = 0 means create (verb='add'); otherwise update (verb='update').
CREATE FUNCTION gideon.knowledge_apply(p_uid text, p_base_rev integer, p_row jsonb, p_verb text, p_host text)
RETURNS text LANGUAGE plpgsql AS $fn$
DECLARE
    r     gideon.knowledge;
    v_new integer;
    v_cur integer;
BEGIN
    IF EXISTS (SELECT 1 FROM gideon.knowledge_ops WHERE uid = p_uid) THEN
        RETURN 'dup';
    END IF;
    r := jsonb_populate_record(NULL::gideon.knowledge, p_row);
    IF p_base_rev = 0 THEN
        INSERT INTO gideon.knowledge (id, expert, slug, kind, title, summary, verified, tags, body, rev,
                                      changed_by, changed_at)
        VALUES (r.id, r.expert, r.slug, r.kind, r.title, r.summary, r.verified, coalesce(r.tags, '[]'::jsonb),
                coalesce(r.body, ''), 1, p_host, now())
        ON CONFLICT (id) DO NOTHING;
        IF NOT FOUND THEN
            SELECT rev INTO v_cur FROM gideon.knowledge WHERE id = r.id;
            RETURN 'conflict:' || coalesce(v_cur::text, 'missing');
        END IF;
        v_new := 1;
    ELSE
        UPDATE gideon.knowledge
           SET kind = r.kind, title = r.title, summary = r.summary, verified = r.verified,
               tags = coalesce(r.tags, '[]'::jsonb), body = coalesce(r.body, ''),
               rev = rev + 1, changed_by = p_host, changed_at = now()
         WHERE id = r.id AND rev = p_base_rev
        RETURNING rev INTO v_new;
        IF NOT FOUND THEN
            SELECT rev INTO v_cur FROM gideon.knowledge WHERE id = r.id;
            RETURN 'conflict:' || coalesce(v_cur::text, 'missing');
        END IF;
    END IF;
    INSERT INTO gideon.knowledge_ops (uid, item_id, verb, rev, host) VALUES (p_uid, r.id, p_verb, v_new, p_host);
    RETURN 'applied:' || v_new;
END
$fn$;
