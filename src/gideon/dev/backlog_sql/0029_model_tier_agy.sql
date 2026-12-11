-- Let model_tier accept the agy backend: tier agy.default for the read-only consult backend agents/agy.py (seed gemini-4-neon-high).
-- The two CHECK constraints from 0014 only allow codex|claude|qwen, so `models set` / seed writes of agy.* would be rejected.
-- Constraint names are the ones PG auto-generated for 0014 (<table>_<column>_check); this only widens them and leaves existing rows alone.
ALTER TABLE gideon.model_tier DROP CONSTRAINT IF EXISTS model_tier_tier_check;
ALTER TABLE gideon.model_tier ADD CONSTRAINT model_tier_tier_check CHECK (tier ~ '^(codex|claude|qwen|agy)\.[a-z0-9_]+$');
ALTER TABLE gideon.model_tier DROP CONSTRAINT IF EXISTS model_tier_backend_check;
ALTER TABLE gideon.model_tier ADD CONSTRAINT model_tier_backend_check CHECK (backend IN ('codex', 'claude', 'qwen', 'agy'));
