+++
id = "msg-entry"
title = "One entry for family messages (shared processing ledger + entry graph)"
summary = "Gmail / Klasso / conversation calendar handle one matter once and push it once: a shared ledger matches by Gmail thread / mail id, Klasso conversation / message id, EXS notice id and text fragments (EXS ↔ Klasso identical passages) and records Gideon's own calendar changes; teacher mail (Gmail), klasso-watch and exs-watch pushes go through the LangGraph entry graph (conversation calendar → schedule diff → one message → push → record)."
expert = "gideon-dev"
paths = ["src/gideon/msgentry/**"]
design = ["docs/design/msg-entry.md", "docs/design/msg-entry-klasso.md", "docs/design/msg-entry-claim.md"]
tests = ["tests/test_msgentry.py", "services/gmail_watch/test_entry_replay.py", "services/klasso_watch/test_entry.py", "tests/test_msgentry_claims.py", "services/exs_watch/test_flow.py"]
+++
- Graph only via `adapters/flowgraph`; the diagram block is in the design doc and checked by `test_msgentry`; one test per conditional edge.
- Ledger `~/.local/state/gideon/msgentry/ledger.json` (flock, atomic write, cleared after 60 days); losing it = back to each watcher's own dedup (extra pushes, never missed ones).
- Atomic claim before pushing (`claims.py`, NAS PG `gideon.msgentry_claim`, `msg-entry-claim.md`): another source holds the same item → don't push; DB unavailable → old path.
- Recorded only after a successful push; on push failure the branch results stay in the record and are pushed again unchanged (⛔ branches not rerun). Calendar writes still happen in the branch via executor + request_id + read-back.
- A new source / push path first checks who else handles the same matter (design doc, "duplicate handling self-check") and joins the entry graph; ⛔ no separate watcher pushing on its own.
