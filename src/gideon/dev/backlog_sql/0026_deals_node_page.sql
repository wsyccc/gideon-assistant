-- Deals KB · model-written node pages (design docs/design/deals-node-page.md; code src/gideon/deals/nodepage.py).
-- deals_node.summary stays the code-composed summary (rewritten on every entry change; fallback); the model page lives in the page
-- columns: written by Codex → Claude, stored only after code checks.
--   page          verified model page (given to Elsa only if page_hash matches the entry hash at read time, else the code summary)
--   page_hash     entry hash when written (same algorithm as items_hash: entry id + version + read-time status + reason)
--   page_input    hash of the material sent to the model: if the entry hash changed but the material did not (e.g. a re-fetch of the
--                 same source only bumped versions), reuse the last verified result without calling the model again
--   page_raw      verified model JSON (for reuse / debugging)
--   page_by       which tier wrote it (codex / claude)
--   page_try_hash / page_tries / page_note: failed attempts and reason for the same entry set; at the cap the code summary is used
--                 until entries change again
-- Table grants follow grants.sql's deals_node (new columns need no extra grant). Rows are never deleted.
ALTER TABLE gideon.deals_node
    ADD COLUMN page            text NOT NULL DEFAULT '',
    ADD COLUMN page_hash       text NOT NULL DEFAULT '',
    ADD COLUMN page_input      text NOT NULL DEFAULT '',
    ADD COLUMN page_raw        jsonb NOT NULL DEFAULT '{}'::jsonb,
    ADD COLUMN page_by         text NOT NULL DEFAULT '',
    ADD COLUMN page_at         timestamptz,
    ADD COLUMN page_try_hash   text NOT NULL DEFAULT '',
    ADD COLUMN page_tries      integer NOT NULL DEFAULT 0 CHECK (page_tries >= 0),
    ADD COLUMN page_note       text NOT NULL DEFAULT '';
