+++
id = "idle-buyers"
title = "Idle-item buyer conversations and sales"
summary = "Muse replies to buyers, Gideon guards: decisions create a confirmation request + Lark buttons for the owner (below-floor declined by code), relayed via muse.chat; conversations are read periodically and only new ones pushed; a sale is recorded and a sale card pushed only after mark-sold is approved."
expert = "gideon-dev"
paths = ["src/gideon/idle/buyers.py", "src/gideon/dev/backlog_sql/0021_idle_buyers.sql"]
design = ["docs/design/idle-buyers.md", "docs/design/idle-inbox-problems.md"]
tests = ["tests/test_idle_buyers.py", "tests/test_muse.py"]
+++
- The floor appears only on the owner's cards; relays to Muse never include it; below-floor requests are declined by code (owner can approve).
- Ordinary buyer replies use the public pickup spot. After the owner approves a meetup, `pickup` and the real address are relayed; `scrub_outbound` checks the specific buyer and the latest approval.
- Relays persist `relay.state=sent` before calling Muse; unknown / crash -> never resent, only the owner is told; failed gets a new request_id.
- `record_sale` only creates a "mark sold" request, never sets sold directly; sale info goes into `draft.sale`. Conversation dedup uses DB signatures + `pushed_mid`; the signature includes "needs a decision", so NONE -> OWNER is pushed again.
- A malformed Muse reply = a system-problem card (never buyer messages, no decision), with the `muse_turn` request id (peek reads are archived under peek's id and read back; if not archived, skip and peek again next round); queued in the state file first, saved on enqueue / dequeue, dequeued only once sent; when full, the oldest archived entries move into dropped batches (sent batches frozen) and backlog cards list request ids; never dropped silently.
- Connector-type cards (one per 24 hours) only for a pure can't-connect sentence: every word in `_CONNECTOR_VOCAB` and a plain structure (no quotes / question marks / mid-sentence colons, buyer not introducing speech); otherwise = may contain buyer words -> format, sent every time.
