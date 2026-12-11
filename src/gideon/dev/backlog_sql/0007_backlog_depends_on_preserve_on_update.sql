-- Fix: 0006's coalesce cannot tell "old client payload lacks the depends_on key" from "caller wants to clear it (= [])".
-- An old client doing an unrelated transition (block/done/note/cards...) on an existing item would silently reset the
-- stored dependencies to [], making the item dispatchable too early. Without touching 0005/0006, this migration tests
-- `p_row ? 'depends_on'` (key presence, not value): new rows (p_base_rev=0) default to []; updates keep the current
-- stored value unless the caller explicitly sends the key.
CREATE OR REPLACE FUNCTION gideon.backlog_apply(p_uid text, p_base_rev integer, p_row jsonb, p_verb text, p_host text)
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
    IF NOT (p_row ? 'depends_on') THEN
        IF p_base_rev = 0 THEN
            r.depends_on := '[]'::jsonb;
        ELSE
            SELECT depends_on INTO r.depends_on FROM gideon.backlog WHERE id = r.id;
        END IF;
    END IF;
    IF p_base_rev = 0 THEN
        INSERT INTO gideon.backlog (id, title, kind, status, priority, expert, feature, cards, depends_on,
                                    created, updated, acceptance, notes, evidence, auto, log, rev, changed_by,
                                    changed_at)
        VALUES (r.id, r.title, r.kind, r.status, r.priority, r.expert, r.feature, r.cards, r.depends_on,
                r.created, r.updated, r.acceptance, r.notes, r.evidence, r.auto, r.log, 1, p_host, now())
        ON CONFLICT (id) DO NOTHING;
        IF NOT FOUND THEN
            SELECT rev INTO v_cur FROM gideon.backlog WHERE id = r.id;
            RETURN 'conflict:' || coalesce(v_cur::text, 'missing');
        END IF;
        v_new := 1;
    ELSE
        UPDATE gideon.backlog
           SET title = r.title, kind = r.kind, status = r.status, priority = r.priority, expert = r.expert,
               feature = r.feature, cards = r.cards, depends_on = r.depends_on, created = r.created,
               updated = r.updated, acceptance = r.acceptance, notes = r.notes, evidence = r.evidence,
               auto = r.auto, log = r.log, rev = rev + 1, changed_by = p_host, changed_at = now()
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
