-- Backlog source of truth: one row per item; `rev` guards against concurrent overwrites; backlog_ops dedupes by op uid (outbox replays never double-write).
-- Run by the schema owner (gideon_admin, not a superuser) via `bin/gideon-dev backlog db migrate --execute`. Edited already-applied files are refused (sha256 check).
CREATE TABLE gideon.backlog (
    id          text PRIMARY KEY CHECK (id ~ '^bl-[0-9a-f]{8}$'),
    title       text NOT NULL CHECK (btrim(title) <> ''),
    kind        text NOT NULL CHECK (kind IN ('feature', 'bug', 'chore', 'idea')),
    status      text NOT NULL CHECK (status IN ('open', 'doing', 'blocked', 'done', 'dropped')),
    priority    text NOT NULL CHECK (priority IN ('P0', 'P1', 'P2', 'P3')),
    expert      text NOT NULL,
    feature     text NOT NULL DEFAULT '',
    created     text NOT NULL,
    updated     text NOT NULL,
    acceptance  jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(acceptance) = 'array'),
    notes       text NOT NULL DEFAULT '',
    evidence    text NOT NULL DEFAULT '',
    auto        boolean NOT NULL DEFAULT false,
    log         jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(log) = 'array'),
    rev         integer NOT NULL DEFAULT 1 CHECK (rev >= 1),
    changed_by  text NOT NULL DEFAULT '',
    changed_at  timestamptz NOT NULL DEFAULT now(),
    CHECK (status <> 'done' OR btrim(evidence) <> '')
);

CREATE TABLE gideon.backlog_ops (
    uid         text PRIMARY KEY,
    item_id     text NOT NULL REFERENCES gideon.backlog (id),
    verb        text NOT NULL,
    rev         integer NOT NULL,
    host        text NOT NULL,
    applied_at  timestamptz NOT NULL DEFAULT now()
);

-- One write = one function call = one transaction: uid already applied -> 'dup'; rev mismatch / id exists -> 'conflict:<db rev>', nothing written;
-- otherwise write the row + record the uid -> 'applied:<new rev>'. p_base_rev = 0 means create.
CREATE FUNCTION gideon.backlog_apply(p_uid text, p_base_rev integer, p_row jsonb, p_verb text, p_host text)
RETURNS text LANGUAGE plpgsql AS $fn$
DECLARE
    r     gideon.backlog;
    v_new integer;
    v_cur integer;
BEGIN
    IF EXISTS (SELECT 1 FROM gideon.backlog_ops WHERE uid = p_uid) THEN
        RETURN 'dup';
    END IF;
    r := jsonb_populate_record(NULL::gideon.backlog, p_row);
    IF p_base_rev = 0 THEN
        INSERT INTO gideon.backlog (id, title, kind, status, priority, expert, feature, created, updated,
                                    acceptance, notes, evidence, auto, log, rev, changed_by, changed_at)
        VALUES (r.id, r.title, r.kind, r.status, r.priority, r.expert, r.feature, r.created, r.updated,
                r.acceptance, r.notes, r.evidence, r.auto, r.log, 1, p_host, now())
        ON CONFLICT (id) DO NOTHING;
        IF NOT FOUND THEN
            SELECT rev INTO v_cur FROM gideon.backlog WHERE id = r.id;
            RETURN 'conflict:' || coalesce(v_cur::text, 'missing');
        END IF;
        v_new := 1;
    ELSE
        UPDATE gideon.backlog
           SET title = r.title, kind = r.kind, status = r.status, priority = r.priority, expert = r.expert,
               feature = r.feature, created = r.created, updated = r.updated, acceptance = r.acceptance,
               notes = r.notes, evidence = r.evidence, auto = r.auto, log = r.log,
               rev = rev + 1, changed_by = p_host, changed_at = now()
         WHERE id = r.id AND rev = p_base_rev
        RETURNING rev INTO v_new;
        IF NOT FOUND THEN
            SELECT rev INTO v_cur FROM gideon.backlog WHERE id = r.id;
            RETURN 'conflict:' || coalesce(v_cur::text, 'missing');
        END IF;
    END IF;
    INSERT INTO gideon.backlog_ops (uid, item_id, verb, rev, host) VALUES (p_uid, r.id, p_verb, v_new, p_host);
    RETURN 'applied:' || v_new;
END
$fn$;
