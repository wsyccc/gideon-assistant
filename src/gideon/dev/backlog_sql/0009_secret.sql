-- Gideon's own secret store: one row per name; value stored in plaintext in the NAS gideon DB (LAN-only, ~/.pgpass auth).
-- Fully separate from dev-harness's dev_harness_secret (read-only for Gideon). sha256 column = sha256(value), for read-back checks; never logged / never in argv.
-- gideon_ro gets no read access (grants.sql grants it to gideon_rw only).
CREATE TABLE gideon.secret (
    name        text PRIMARY KEY CHECK (name ~ '^[a-z0-9][a-z0-9._-]{1,60}$'),
    value       text NOT NULL CHECK (value <> ''),
    sha256      text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    rev         integer NOT NULL DEFAULT 1 CHECK (rev >= 1),
    changed_by  text NOT NULL DEFAULT '',
    changed_at  timestamptz NOT NULL DEFAULT now()
);
