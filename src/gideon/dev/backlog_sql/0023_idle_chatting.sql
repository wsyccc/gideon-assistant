-- One-message idle selling: the owner sends photos + one sentence in the Elsa DM -> item enters chatting on registration (draft revised back and forth in chat);
-- only an explicit owner approval of the latest preview moves it to approved and hands it to Muse. The state flow is defined only in code (gideon.idle.store.FLOW).
ALTER TABLE gideon.idle_item DROP CONSTRAINT idle_item_status_check;
ALTER TABLE gideon.idle_item ADD CONSTRAINT idle_item_status_check
    CHECK (status IN ('registered', 'researched', 'drafted', 'approved', 'revising', 'chatting', 'reviewing', 'publishing',
                      'listed', 'sold', 'withdrawn'));
