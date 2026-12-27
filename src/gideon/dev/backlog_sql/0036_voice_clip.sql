-- Voice recording library (docs/design/voice-speak.md): synthesized, text-verified audio lives in a NAS directory; here: text / vector / path /
-- voice version / engine version. If any key part changes, old recordings no longer match. embedding is a unit vector (real[]), cosine = dot product, computed in the DB.
CREATE TABLE gideon.voice_clip (
    id             bigserial PRIMARY KEY,
    library        text NOT NULL,          -- recording directory (acceptance config and the real library can share one table without interfering)
    voice_id       text NOT NULL,
    voice_version  text NOT NULL,
    voice_sha      text NOT NULL,
    engine_tag     text NOT NULL,
    moods          text NOT NULL,
    spoken         text NOT NULL CHECK (btrim(spoken) <> ''),
    path           text NOT NULL,
    audio_sha256   text NOT NULL,
    audio_s        real NOT NULL DEFAULT 0,
    mlx_audio      text NOT NULL DEFAULT '',
    model_revision text NOT NULL DEFAULT '',
    embedding      real[],
    created_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (library, voice_id, voice_version, voice_sha, engine_tag, moods, spoken)
);
