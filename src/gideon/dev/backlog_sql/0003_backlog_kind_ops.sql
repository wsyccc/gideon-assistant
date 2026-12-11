-- kind=ops: dispatch hands diagnostics / operations items to the item's domain expert instead of gideon-dev (which only
-- gets code changes). Only widens the CHECK constraint; no new columns, backlog_apply unchanged.
ALTER TABLE gideon.backlog DROP CONSTRAINT backlog_kind_check;
ALTER TABLE gideon.backlog ADD CONSTRAINT backlog_kind_check CHECK (kind IN ('feature', 'bug', 'chore', 'idea', 'ops'));
