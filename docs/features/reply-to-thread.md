+++
id = "reply-to-thread"
title = "Background results go back to the original thread (source thread → executor ctx.origin → push reply)"
summary = "Something Alex asked in an Elsa thread that runs in the background (live deals search) answers in that thread, ⛔ not in a new DM; only a rejected reply falls back to a DM."
expert = "gideon-dev"
paths = ["src/gideon/replyto.py"]
design = ["docs/design/reply-to-thread.md"]
tests = ["tests/test_replyto.py", "tests/test_notify_reply_to.py", "tests/test_deals_reply_to.py", "services/feishu_bot/test_reply_to_thread.py"]
+++
- The bot wraps the executor each turn with `replyto.WithOrigin` (only 1:1 chats without an explicit request for a DM); executor `Context.origin`; `deals.search` records `reply_to` in the job record.
- Push `notify.owner_push` arg `reply_to` → `notifyfeishu.deliver` uses reply_in_thread under the original message, retries the same target, falls back to DM on rejection and records `thread_error`, reads back that it is in the thread.
- Before falling back to a DM, the 24h same-text dedup is checked again for the DM (DeliverFlow `fallback` node); a queued running receipt only counts for the same thread.
