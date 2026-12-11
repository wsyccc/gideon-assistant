-- Idle listing publishing: owner approves the draft -> Muse reviews it (reviewing, incl. waiting for the owner to accept Muse edits, photo push) -> Muse publishes
-- (publishing, waiting for the link read-back) -> listed. Sub-steps live in draft.publish (jsonb); the state flow is defined only in code (gideon.idle.store.FLOW).
ALTER TABLE gideon.idle_item DROP CONSTRAINT idle_item_status_check;
ALTER TABLE gideon.idle_item ADD CONSTRAINT idle_item_status_check
    CHECK (status IN ('registered', 'researched', 'drafted', 'approved', 'revising', 'reviewing', 'publishing',
                      'listed', 'sold', 'withdrawn'));
