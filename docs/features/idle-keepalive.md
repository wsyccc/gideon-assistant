+++
id = "idle-keepalive"
title = "Idle listing keepalive"
summary = "Asks Muse daily for each live listing's status and expiry, asks Muse to renew near expiry and reads back the new expiry with a separate question; for long-unanswered listings sends a price-drop confirmation card with the market price, changed only after an owner tap and read back."
expert = "gideon-dev"
paths = ["src/gideon/idle/keepalive.py", "src/gideon/idle/keepalive_assistant.py", "src/gideon/idle/keepaliveflow.py", "src/gideon/dev/backlog_sql/0022_idle_keepalive.sql"]
design = ["docs/design/idle-keepalive.md", "docs/design/idle-keepalive-noexp.md", "docs/design/idle-keepalive-assistant.md", "docs/design/idle-keepalive-graph.md"]
tests = ["tests/test_idle_keepalive.py", "tests/test_idle_assistant.py", "tests/test_idle_graphs.py"]
+++
- Renewal persists `renew.state=sent` before calling; unknown / crash / read-back timeout are never resent by cooldown (only a new expiry or the owner's `keepalive-release` releases); only failed gets a new request_id; Muse saying renewed is only claimed, done once a later expiry is read back.
- Price drops are never automatic: `idle_ask` kind=keepalive_price + market-price card, never below the floor, the floor never in Muse prompts; a decline doesn't bother Muse.
- Muse awaiting approval: status checks kind=read and renewals kind=renew are verified and tapped via `muse.approve`; only mismatched / unrecognized sheets produce a card. Price-change approvals relayed from a price drop are verified by buyers (kind=price); handed to Alex / unknown approval results are also recorded approved and wait for the current price read-back (`idle-relay-approval.md`).
- Draft writes carry `expect_rev`; cards are stored in `keepalive.notices` and cleared only with a message_id.
- The platform bot's (Marketplace Assistant) "Have you sold this item?" is ⛔ never a buyer / an owner decision: once recognized, per the records (listed in the DB + Muse reads ACTIVE) Muse replies "not sold yet"; sent is persisted before asking, done only when `ASSISTANT: NONE` reads back; Alex is asked only if the records are unclear; still PENDING after an hour = ask again with a new rid (≤3); ⛔ no new message while an approval sheet is up (`idle-keepalive-assistant.md`).
- Current price on the live listing ≠ record → the record follows (Alex changed it, ⛔ don't ask; below floor, tell once).
