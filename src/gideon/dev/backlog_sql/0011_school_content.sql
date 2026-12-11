-- School content cache: content seen by Klasso / EXS watchers is stored in the gideon DB; Elsa checks the cache before deciding on a live lookup.
-- One (source, ext_id) can have many versions: a changed content hash = a new version row; the old one gets is_current=false and superseded_at;
-- unchanged content only refreshes verified_at (= last confirmation it is still current). embedding is a unit vector (real[]), cosine = dot product, computed in the DB.
CREATE TABLE gideon.school_content (
    id              bigserial PRIMARY KEY,
    source          text NOT NULL CHECK (source IN ('klasso', 'exs')),
    ext_id          text NOT NULL CHECK (btrim(ext_id) <> ''),
    version         integer NOT NULL CHECK (version >= 1),
    is_current      boolean NOT NULL DEFAULT true,
    kind            text NOT NULL DEFAULT '',
    klass           text NOT NULL DEFAULT '',
    title           text NOT NULL DEFAULT '',
    body            text NOT NULL DEFAULT '',
    attachment_text text NOT NULL DEFAULT '',
    image_caption   text NOT NULL DEFAULT '',
    url             text NOT NULL DEFAULT '',
    published_at    timestamptz,
    published_day   date,
    fetched_at      timestamptz NOT NULL DEFAULT now(),
    verified_at     timestamptz NOT NULL DEFAULT now(),
    content_hash    text NOT NULL,
    embedding       real[],
    superseded_at   timestamptz,
    UNIQUE (source, ext_id, version)
);
CREATE UNIQUE INDEX school_content_current_idx ON gideon.school_content (source, ext_id) WHERE is_current;
CREATE INDEX school_content_day_idx ON gideon.school_content (published_day) WHERE is_current;

-- One write = one function call = one transaction: same hash -> 'same:<version>' (refresh verified_at); hash changed -> mark old superseded,
-- insert new -> 'newver:<version>'; no previous version -> 'new:1'. An advisory lock per (source, ext_id) serializes concurrent writes, so there are never two current rows.
CREATE FUNCTION gideon.school_content_put(p jsonb) RETURNS text LANGUAGE plpgsql AS $fn$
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
