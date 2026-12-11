# Family face recognition: concurrency, permissions, expiry and dedup (split out of `face-id.md`)

- `<state dir>/face/` and `enroll/` are always 0700, JSON files 0600 (crops of unidentified faces must not be readable by other local users); writes use a unique temp name then atomic replace.
- Gallery / push records / naming read-modify-write is serialized by `gallery.locked()` (`face/.lock`); corrections and naming re-read the gallery inside the lock; re-clustering writing `clusters.json` and propose reading it take the same lock.
- Montages go to `enroll/montage/<batch>/` and never overwrite an older batch; `clusters.json` switches to the new batch atomically inside the lock, so an old montage's images and numbers always belong to one batch.
- Batch id = second-resolution timestamp + random suffix; naming checks the batch in the thread evidence inside the lock and rejects replies to old montages (never names by new numbers, never deletes the new batch).
- `scan` records a photo as processed only if it was actually fetched (failed ssh fetches retry next run). Push records older than 30 days can't be used for corrections and are deleted from disk: klasso-watch calls `prune_records()` every round, and corrections prune inside the lock first.
- Corrections are deduplicated by Feishu message_id: applied ids (timestamped, kept for the record lifetime, never truncated by count) live in `gallery.json` `applied_msgs`, written in the same atomic write as the gallery change (a crash before logging can't apply twice).
- While the worker runs, fd 1 / `sys.stdout` point at stderr; stdout carries only the final JSON; a raising op still returns `{"ok": false}` (insightface's download prints can't break the protocol).
- "Not X" matching several faces recognized as X -> ask which image / left-center-right and change only that one.
