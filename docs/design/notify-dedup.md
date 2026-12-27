# Bark push dedup / dev-session dry-run

> The functions now live in `notifyflow.py`; three more fixes are in `notify-flow.md`.

## Failure mode

A dev session repeatedly validating `onboard.py` business logic ran, at least 9 times, `rm -f ~/.local/state/gideon/onboard/asked.json && bin/gideon say
"特斯拉电量/特斯拉车电量/Tesla Fleet 怎么配"` (a "Tesla battery / how to set up Tesla Fleet" question) — deleting its own "already asked" local state file and rerunning,
which really pushed the same "set up Tesla Fleet" prompt to the owner's phone 8–10 times.

## Root cause

`onboard.request()` deduplicated only in a local json owned by the business layer (`asked.json`), which was also the only gate in the whole chain
against "really, stop pushing Bark" — delete the file and the business layer thinks it never asked, generates a fresh `request_id` and calls the executor;
executor `request_id` idempotency guarantees "the same request_id never reruns", not "the same thing asked again under a new request_id".
The safety boundary was a local file, and local files can be `rm`'d.

## Two hard gates, in `notify.owner_push`, not in the business layer

`owner_push` in `connectors/notify.py` (expert `gideon-ha`, card `connector-ha`) is now the safety boundary shared by **all** Bark
pushes — it is the only function that actually hits the server's Bark, so whatever dedup the business layers do, this guarantee holds.

### 1. 24h same-title + body dedup (`_recent_duplicate`)

Query `ctx.store` (the `receipts` table in `gideon.db`, which the executor already writes): if any `notify.owner_push` in the last 24h
had an identical `title`/`body` and really sent (`_is_real_send`, excluding dedup-short-circuited records), short-circuit
`send()` and return `{"ok": true, "deduped": true, "dedup_of": "<previous request_id>"}`. These are persisted receipts, so
deleting `asked.json` or using a fresh `request_id` cannot bypass it. To really resend: explicit `force=true` (recorded in the receipt
`result_json`, visible via `bin/gideon receipts`). ⚠ The query **must exclude this call's own `ctx.request_id`** —
`Executor.execute` inserts a `running` receipt with this `request_id` before calling the handler, and since `running`
counts as "really sent" (below), not excluding it makes every fresh call treat its own row as "already sent",
with `dedup_of` equal to itself, and nothing ever gets sent (see `docs/design/notify-dedup-review-log.md`).

### 2. Dev sessions default to dry-run, at most 1 real push per session

`GIDEON_DISPATCH_SESSION` set (source of truth `core.executor.DISPATCH_SESSION_ENV`; `dev.relay.DISPATCH_ENV`
references the same constant) = a dev session doing real-machine verification, not production traffic (the owner's own calls and cron/launchd never carry it).

- **Without `real=true`**: `raise BeforeEffectError` directly, with the message carrying "content that would be pushed + 24h dedup readback" — that is
  the "print what would be pushed + read back dedup records", delivered through the exception (= a `failed` receipt, no side effect, the business layer will not mistake it for sent).
- **With `real=true`**: check whether this session already really pushed within `SESSION_LOOKBACK` (30 days, deliberately generous)
  (`_session_attempted`, against the separate `capability_attempts` table) — if not, allow it (content dedup still applies unless
  `force=true`), persisting `store.mark_attempt(...)` **before** sending, without relying on the handler being able to report back after `send()`;
  **already used** → `BeforeEffectError` again, pointing back to the default dry-run without `real=true`. Calls short-circuited by content dedup (`deduped`) do not consume quota — no network request was made.

### Why the checks live in the handler, and session quota in its own table

`request_id` idempotency is a generic guarantee shared by all write capabilities (`core/executor.py`); 24h content dedup / dry-run are
`notify.owner_push`'s own business rules, and `Context` carries `store` so such handlers can query receipts. The session-quota table
(`Store.mark_attempt`/`count_attempts`) does not reuse `receipts`: `mark_attempt` is written **before** the real `send()`
call, so success, failure, exception or a killed process are all already persisted — relying on the handler's return value (the earlier approach) would silently
miss the attempt when `send()` raises.

## Extra shell-gate blocks

`_state_rm` / `_dispatch_env_tamper` / `_state_dir_redirect` (`shellgate.py`, `bypass` family): details at the top of `notify-dedup-review-log.md`.

## Adversarial review

`bin/gideon-dev review` ran repeatedly (each round reviewing the previous round's fixes) until clean; findings are listed in `docs/design/notify-dedup-review-log.md`
(mostly variants bypassing the `_dispatch_env_tamper`/`_state_dir_redirect` shell checks, and the unknown-vs-failed rules in `_remote.py`/
`bark_push.py`).

## Known limits / deliberately not fixed

- The 24h window compares `title`+`body` exactly, no fuzzy matching — one changed character counts as new (matching `onboard.py`'s original
  "a new version must be able to re-push" semantics).
- `onboard.py`'s `asked.json` stays — it tracks conversational context (whether step text changed), not a safety boundary, and is no longer the only defense.
- **Dedup state is not shared across hosts** (a known architectural limit, not introduced here): `ctx.store` is the local SQLite of **whichever machine
  the call runs on** — the same content called from mac and then from rusty within 24h is pushed once by each. `store.py`
  documents this for v1; moving to PG on Friday solves it. mac/rusty only use it for `svchealth.py` local-service silence
  monitoring (never the same content); the failure above was repeated calls on a single machine, now blocked.
- **`side_effect=True` is conservative**: missing Bark config / script crashes (clearly before the HTTP request) are also recorded as `unknown`,
  suppressing notifications that should retry — the opposite direction of the "too many pushes" problem; accepted, no extra classification in `bark_push.py`.
- **Env detection is not a sandbox**: it matches text patterns, not runtime isolation, so equivalent commands could in theory evade it — `ssh server
  'bin/gideon …'` (a remote SSH session does not inherit local env vars) or `sudo bin/gideon …` (resets the env by default) keep
  `GIDEON_DISPATCH_SESSION` from reaching the process that runs the handler, so the call is treated as production; that is the process-boundary limit of
  environment variables, not a missing check. The goal is to stop organically occurring attempts like the incident, not a deliberate
  attacker; the truly unbypassable guarantee is always the persisted receipts in `gideon.db`.
- **A `running` row killed while waiting for the lock may suppress a legitimate notification** (accepted trade-off):
  `Executor.execute` first inserts `running` via `store.begin()`, **then** takes the per-capability mutex — if the process is killed while queued
  (never having entered `send()`), the row looks the same as "handler running, may already have sent"
  and `_is_real_send` treats it as possibly sent, suppressing legitimate re-pushes of the same content for 24h.
  This window is narrower than crashing during the handler (it needs concurrent queuing on the same capability), and it fails toward "fewer pushes", not
  "more", the opposite of the problem fixed here; `running` is not split into sub-states for this narrow window.


## Plain-language output gate
The `notify.owner_push` body first passes `gideon.plainout.gate` (three plain sections; fail → rewrite → code template), then dedup / send. See `docs/design/plain-reply.md`.

## Readback for split long pushes
`verify_push`: when a Feishu delivery has `parts` (long body continued in a thread), `parts_readback` must have as many entries as `parts` and all ok to count as confirmed, otherwise unknown (⛔ no rerun). See `lark-long.md`.

## Verbatim-relay category
Dedup only honors older receipts of the same category that already have a result; see `owner-dm.md`.

## Replies to the original thread
Same-text dedup only honors pushes sent to the same place (`notify._same_place`: thread / DM; an unknown destination counts as the same place); the dedup result carries `dedup_via`. See `reply-to-thread.md`.
