-- school_content_put checks base_hash inside the advisory lock (hash of the current version the caller merged old attachments from; no current version = '').
-- If the current version changed between read and write -> return 'retry:'; the caller re-reads and re-merges instead of overwriting a newer full version. No base_hash key in p = no check.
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
        UPDATE gideon.school_content SET verified_at = now(), fetched_at = now(), embedding = coalesce(embedding, emb)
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
