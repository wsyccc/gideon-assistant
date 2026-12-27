-- Online settings for cloud model selection (manual docs/design/model-panel.md).
-- model_order: tiers whose order Alex changed (engines NULL = restore default); changes audited with tier changes in gideon.model_tier_log (tier='order:<tier>').
-- model_catalog: snapshot of the models each vendor account can actually use (read by machines without that CLI). Both tables only insert / update, never delete rows.
CREATE TABLE gideon.model_order (
    level       text PRIMARY KEY CHECK (level ~ '^[a-z0-9_]+$'),
    engines     jsonb CHECK (engines IS NULL OR jsonb_typeof(engines) = 'array'),
    rev         integer NOT NULL DEFAULT 1 CHECK (rev >= 1),
    changed_by  text NOT NULL DEFAULT '',
    changed_at  timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE gideon.model_catalog (
    engine      text PRIMARY KEY CHECK (engine IN ('claude', 'codex', 'agy')),
    models      jsonb NOT NULL CHECK (jsonb_typeof(models) = 'array'),
    fetched_by  text NOT NULL DEFAULT '',
    fetched_at  timestamptz NOT NULL DEFAULT now()
);
