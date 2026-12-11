-- Findings (pitfalls): past bugs grouped by feature-card id (symptom / root cause / category / violated invariant / guardrail / evidence path).
-- Read side: before editing a file, map file -> feature card and inject that feature's findings into context. Rows are never deleted (status: hypothesis / verified).
CREATE TABLE gideon.finding (
    id           text PRIMARY KEY CHECK (id ~ '^gf-[0-9a-f]{8}$'),
    feature      text NOT NULL DEFAULT '_unclassified' CHECK (btrim(feature) <> ''),
    title        text NOT NULL CHECK (btrim(title) <> ''),
    phenomenon   text NOT NULL DEFAULT '',
    root_cause   text NOT NULL DEFAULT '',
    category     text NOT NULL DEFAULT '',
    invariant    text NOT NULL DEFAULT '',
    guardrail    text NOT NULL DEFAULT '',
    evidence     text NOT NULL DEFAULT '',
    status       text NOT NULL DEFAULT 'hypothesis' CHECK (status IN ('verified', 'hypothesis')),
    backlog_id   text NOT NULL DEFAULT '',
    source_card  text CHECK (source_card IS NULL OR btrim(source_card) <> ''),
    created      timestamptz NOT NULL DEFAULT now(),
    updated      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX finding_feature_idx ON gideon.finding (feature);
CREATE UNIQUE INDEX finding_source_card_idx ON gideon.finding (source_card) WHERE source_card IS NOT NULL;
