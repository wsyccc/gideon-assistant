-- Listing keepalive (src/gideon/idle/keepalive.py): when a listing gets no interest for a long time, Gideon's own price-drop suggestion also goes through an idle_ask confirmation
-- (kind = 'keepalive_price'; Muse is told to change the price only after the owner approves; on decline Muse is not bothered, since there is no buyer to turn down).
-- Status checks / renewals / read-backs are stored in idle_item.draft.keepalive (jsonb); no new table.
ALTER TABLE gideon.idle_ask DROP CONSTRAINT idle_ask_kind_check;
ALTER TABLE gideon.idle_ask ADD CONSTRAINT idle_ask_kind_check
    CHECK (kind IN ('concession', 'meetup', 'price_change', 'mark_sold', 'other', 'keepalive_price'));
