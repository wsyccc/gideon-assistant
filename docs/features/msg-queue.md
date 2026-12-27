+++
id = "msg-queue"
title = "Unified inbound message queue"
summary = "Conversation requests become envelopes in a NAS PG queue, claimed by lane key: serial within a thread, parallel across threads; Feishu plugs in via queued.py."
expert = "gideon-dev"
paths = ["src/gideon/msgq/**", "config/msgq.toml"]
design = ["docs/design/msg-queue.md"]
tests = ["tests/test_msgq.py"]
+++
- One batch per thread at a time; a new message while handling = void and redo (`cancelled()`); `seal()` before committing actions.
- The receive thread only writes to local disk; busy / void / seal are decided in memory, `pool.gate` ⛔ never held across network calls.
- Record `sends` before replying: if already sent on reclaim, ⛔ don't redo.
- In the bot, state files read and written across model calls always use `bot._load` / `_save` (`statefile` three-way merge), ⛔ never overwrite whole.
- Wrap new slow call sites (model / read-only fetch) in `turnlock.released()`; writes ⛔ never yield.
- Rollback: `bots = []` in `config/msgq.toml`.
