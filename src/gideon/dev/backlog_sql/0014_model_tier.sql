-- Gideon's own model tier table: tier -> backend + model + reasoning effort; every host's runner reads it. Separate from the dev-harness tier table.
-- Audit: model_tier_log records one row per change (old -> new). Rows are never deleted.
CREATE TABLE gideon.model_tier (
    tier        text PRIMARY KEY CHECK (tier ~ '^(codex|claude|qwen)\.[a-z0-9_]+$'),
    backend     text NOT NULL CHECK (backend IN ('codex', 'claude', 'qwen')),
    model       text NOT NULL DEFAULT '',
    effort      text NOT NULL DEFAULT '',
    rev         integer NOT NULL DEFAULT 1 CHECK (rev >= 1),
    changed_by  text NOT NULL DEFAULT '',
    changed_at  timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE gideon.model_tier_log (
    id          bigserial PRIMARY KEY,
    tier        text NOT NULL,
    old         jsonb,
    new         jsonb NOT NULL,
    changed_by  text NOT NULL DEFAULT '',
    changed_at  timestamptz NOT NULL DEFAULT now()
);
