-- Weekly school routine: recurring facts (specialist classes such as library / PE / music / swimming / ThinkLab, bring-something days) stored as subject + weekday + class;
-- source = school announcements / image transcriptions (evidence_ref points at school_content) or a family member's confirmation in any chat (confirmed_by set, highest priority).
-- Rows are never deleted; corrections only mark them voided.
CREATE TABLE gideon.school_routine (
    id           bigserial PRIMARY KEY,
    subject      text NOT NULL CHECK (btrim(subject) <> ''),
    weekday      smallint NOT NULL CHECK (weekday BETWEEN 1 AND 7),
    klass        text NOT NULL DEFAULT '',
    note         text NOT NULL DEFAULT '',
    evidence     text NOT NULL CHECK (btrim(evidence) <> ''),
    evidence_ref text NOT NULL DEFAULT '',
    confirmed_by text NOT NULL DEFAULT '',
    noted_on     date NOT NULL DEFAULT current_date,
    voided       boolean NOT NULL DEFAULT false,
    created      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (subject, weekday, klass, evidence_ref, confirmed_by)
);
CREATE INDEX school_routine_live_idx ON gideon.school_routine (subject) WHERE NOT voided;

-- On the same hash (only an image's signed URL changed) refresh url: Klasso image URLs carry expiring signatures and Elsa needs the latest to fetch images. Otherwise same logic as 0012.
CREATE OR REPLACE FUNCTION gideon.school_content_put(p jsonb) RETURNS text LANGUAGE plpgsql AS $fn$
DECLARE
    cur gideon.school_content;
    v   integer;
    emb real[];
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('school_content:' || (p->>'source') || ':' || (p->>'ext_id')));
    IF p->'embedding' IS NOT NULL AND jsonb_typeof(p->'embedding') = 'array' THEN
        emb := ARRAY(SELECT jsonb_array_elements_text(p->'embedding')::real);
    END IF;
    SELECT * INTO cur FROM gideon.school_content
     WHERE source = p->>'source' AND ext_id = p->>'ext_id' AND is_current;
    IF p ? 'base_hash' AND coalesce(cur.content_hash, '') <> coalesce(p->>'base_hash', '') THEN
        RETURN 'retry:' || coalesce(cur.version, 0);
    END IF;
    IF FOUND AND cur.content_hash = p->>'content_hash' THEN
        UPDATE gideon.school_content SET verified_at = now(), fetched_at = now(), embedding = coalesce(embedding, emb),
               url = CASE WHEN p->>'source' = 'klasso' AND coalesce(p->>'url', '') <> '' THEN p->>'url' ELSE url END
         WHERE id = cur.id;
        RETURN 'same:' || cur.version;
    END IF;
    IF FOUND THEN
        UPDATE gideon.school_content SET is_current = false, superseded_at = now() WHERE id = cur.id;
        v := cur.version + 1;
    ELSE
        v := 1;
    END IF;
    INSERT INTO gideon.school_content (source, ext_id, version, kind, klass, title, body, attachment_text,
                                       image_caption, url, published_at, published_day, content_hash, embedding)
    VALUES (p->>'source', p->>'ext_id', v, coalesce(p->>'kind', ''), coalesce(p->>'klass', ''),
            coalesce(p->>'title', ''), coalesce(p->>'body', ''), coalesce(p->>'attachment_text', ''),
            coalesce(p->>'image_caption', ''), coalesce(p->>'url', ''),
            nullif(p->>'published_at', '')::timestamptz, nullif(p->>'published_day', '')::date,
            p->>'content_hash', emb);
    RETURN CASE WHEN v = 1 THEN 'new:1' ELSE 'newver:' || v END;
END
$fn$;
