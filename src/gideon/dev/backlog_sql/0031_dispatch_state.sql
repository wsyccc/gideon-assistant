-- Dispatch state in the DB (manual docs/design/dispatch-state-db.md): order.txt / drain / current.json /
-- history.jsonl / events.jsonl used to be local files on the dispatch machine while the backlog lives in this DB, so the two could disagree (backlog done but code not in main,
-- moving to friday needed file copies, other machines could not see parked). Now same DB as the backlog; claim / release = one function call = one transaction.
--
-- Switch point = a row in dispatch_mode: the dispatch machine's first tick imports its old files once (this row written in the same transaction, row counts checked on read-back),
-- after that every machine reads and writes only the DB; without the row old and new code both use files as before (no divergence during transition).
CREATE TABLE gideon.dispatch_mode (
    one          boolean PRIMARY KEY DEFAULT true CHECK (one),
    host         text NOT NULL,
    batch        text NOT NULL,
    counts       jsonb NOT NULL DEFAULT '{}'::jsonb,
    imported_at  timestamptz NOT NULL DEFAULT now()
);

-- Human-set dispatch order (was order.txt): smaller pos goes first. Whole-table replacement only via dispatch_set_order (base comparison, no lost cross-machine read-modify-write).
CREATE TABLE gideon.dispatch_queue (
    item  text PRIMARY KEY CHECK (item ~ '^bl-[0-9a-f]{8}$'),
    pos   integer NOT NULL,
    at    timestamptz NOT NULL DEFAULT now()
);

-- Switches (was the drain file): a name='drain' row = draining / paused (stop after the current item, tick starts nothing).
CREATE TABLE gideon.dispatch_flag (
    name  text PRIMARY KEY CHECK (name IN ('drain')),
    note  text NOT NULL DEFAULT '',
    host  text NOT NULL DEFAULT '',
    at    timestamptz NOT NULL DEFAULT now()
);

-- Current item (was current.json): exactly one row slot='main'; empty item = nothing dispatching. Changed only via dispatch_claim / dispatch_release.
CREATE TABLE gideon.dispatch_current (
    slot        text PRIMARY KEY DEFAULT 'main' CHECK (slot = 'main'),
    item        text CHECK (item IS NULL OR item ~ '^bl-[0-9a-f]{8}$'),
    session_id  text,
    host        text NOT NULL DEFAULT '',
    rec         jsonb NOT NULL DEFAULT '{}'::jsonb,
    claimed_at  timestamptz,
    CHECK (item IS NULL OR btrim(coalesce(session_id, '')) <> '')
);
INSERT INTO gideon.dispatch_current (slot) VALUES ('main');

-- Dispatch history (was history.jsonl, one result per session) and queue events (was events.jsonl). batch = batch id of the one-time import (empty for live writes).
CREATE TABLE gideon.dispatch_history (
    id     bigserial PRIMARY KEY,
    at     timestamptz NOT NULL DEFAULT now(),
    item   text NOT NULL DEFAULT '',
    host   text NOT NULL DEFAULT '',
    rec    jsonb NOT NULL,
    batch  text
);
CREATE INDEX dispatch_history_item_idx ON gideon.dispatch_history (item, id);

CREATE TABLE gideon.dispatch_event (
    id     bigserial PRIMARY KEY,
    at     timestamptz NOT NULL DEFAULT now(),
    kind   text NOT NULL DEFAULT '',
    host   text NOT NULL DEFAULT '',
    rec    jsonb NOT NULL,
    batch  text
);
CREATE INDEX dispatch_event_at_idx ON gideon.dispatch_event (at);

-- Claim = one transaction: current-item row FOR UPDATE SKIP LOCKED (someone else claiming → 'busy') → another item dispatching and not a takeover → 'busy:<item>'
-- → new claim while draining → 'drained' → backlog row FOR UPDATE SKIP LOCKED (another transaction editing → 'taken') → status differs from what the caller saw
-- → 'conflict:<status>' → p_uid non-empty: backlog open → doing (backlog_apply, rev mismatch → 'conflict:...') → write current item + event.
-- Any error (constraint / type) rolls back the whole function: backlog and current item change together or not at all.
-- p_takeover = caller holds the cross-machine single-flight lock (dblock): any current item left in the DB is from a dead old process and may be taken over.
CREATE FUNCTION gideon.dispatch_claim(p_item text, p_session text, p_host text, p_rec jsonb, p_expect text,
                                      p_uid text, p_base_rev integer, p_row jsonb, p_takeover boolean, p_new boolean)
RETURNS text LANGUAGE plpgsql AS $fn$
DECLARE
    c      gideon.dispatch_current;
    st     text;
    v      text;
    stale  text := '';
BEGIN
    SELECT * INTO c FROM gideon.dispatch_current WHERE slot = 'main' FOR UPDATE SKIP LOCKED;
    IF NOT FOUND THEN
        RETURN 'busy';
    END IF;
    IF c.item IS NOT NULL AND NOT (c.item = p_item AND c.host = p_host) THEN
        IF NOT p_takeover THEN
            RETURN 'busy:' || c.item;
        END IF;
        stale := c.item;
    END IF;
    IF p_new AND EXISTS (SELECT 1 FROM gideon.dispatch_flag WHERE name = 'drain') THEN
        RETURN 'drained';
    END IF;
    SELECT status INTO st FROM gideon.backlog WHERE id = p_item FOR UPDATE SKIP LOCKED;
    IF NOT FOUND THEN
        RETURN 'taken';
    END IF;
    IF st IS DISTINCT FROM p_expect THEN
        RETURN 'conflict:' || st;
    END IF;
    IF p_uid IS NOT NULL THEN
        v := gideon.backlog_apply(p_uid, p_base_rev, p_row, 'start', p_host);
        IF v <> 'dup' AND v NOT LIKE 'applied:%' THEN
            RETURN 'conflict:' || v;
        END IF;
    END IF;
    UPDATE gideon.dispatch_current
       SET item = p_item, session_id = p_session, host = p_host, rec = p_rec, claimed_at = now()
     WHERE slot = 'main';
    INSERT INTO gideon.dispatch_event (kind, host, rec)
    VALUES ('claim', p_host, jsonb_build_object('item', p_item, 'session', p_session, 'started', p_uid IS NOT NULL,
                                               'took_over', stale));
    RETURN 'claimed';
END
$fn$;

-- Release = one transaction: clear only if the current item is this item + this session (leave one taken over by someone else → 'not_current'), history row in the same transaction.
CREATE FUNCTION gideon.dispatch_release(p_item text, p_session text, p_host text, p_hist jsonb)
RETURNS text LANGUAGE plpgsql AS $fn$
DECLARE
    c  gideon.dispatch_current;
    v  text := 'not_current';
BEGIN
    SELECT * INTO c FROM gideon.dispatch_current WHERE slot = 'main' FOR UPDATE;
    IF c.item = p_item AND c.session_id = p_session THEN
        UPDATE gideon.dispatch_current SET item = NULL, session_id = NULL, rec = '{}'::jsonb, claimed_at = NULL
         WHERE slot = 'main';
        v := 'released';
    END IF;
    IF p_hist IS NOT NULL THEN
        INSERT INTO gideon.dispatch_history (item, host, rec) VALUES (p_item, p_host, p_hist);
    END IF;
    RETURN v;
END
$fn$;

-- Replace the whole queue order: non-empty p_base = what the caller read for read-modify-write; DB changed since → 'conflict' (nothing written).
CREATE FUNCTION gideon.dispatch_set_order(p_ids text[], p_base text[])
RETURNS text LANGUAGE plpgsql AS $fn$
DECLARE
    cur text[];
BEGIN
    LOCK TABLE gideon.dispatch_queue IN SHARE ROW EXCLUSIVE MODE;
    SELECT coalesce(array_agg(item ORDER BY pos), '{}') INTO cur FROM gideon.dispatch_queue;
    IF p_base IS NOT NULL AND cur IS DISTINCT FROM p_base THEN
        RETURN 'conflict';
    END IF;
    DELETE FROM gideon.dispatch_queue;
    INSERT INTO gideon.dispatch_queue (item, pos)
    SELECT x, min(n)::integer FROM unnest(p_ids) WITH ORDINALITY AS t(x, n) GROUP BY x;
    RETURN 'ok';
END
$fn$;

DO $g$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gideon_rw') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON gideon.dispatch_queue, gideon.dispatch_flag TO gideon_rw;
        GRANT SELECT, UPDATE ON gideon.dispatch_current TO gideon_rw;
        GRANT SELECT, INSERT ON gideon.dispatch_mode, gideon.dispatch_history, gideon.dispatch_event TO gideon_rw;
        GRANT USAGE ON SEQUENCE gideon.dispatch_history_id_seq, gideon.dispatch_event_id_seq TO gideon_rw;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gideon_ro') THEN
        GRANT SELECT ON gideon.dispatch_mode, gideon.dispatch_queue, gideon.dispatch_flag, gideon.dispatch_current,
                        gideon.dispatch_history, gideon.dispatch_event TO gideon_ro;
    END IF;
END
$g$;
