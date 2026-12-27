# Background results return to the original thread

> Problem: results of a live deals search asked in a thread were sent elsewhere.
> Code: `src/gideon/replyto.py`, `notifyfeishu.deliver(reply_to=)`, `core/executor.py` (`Context.origin`), `deals/live.py::start`,
> `services/deals_kb/live.py::run_job`, `feishu_bot/turnintake.py::gate`. Tests `tests/test_replyto.py`,
> `tests/test_notify_reply_to.py`, `tests/test_deals_reply_to.py`, `services/feishu_bot/test_reply_to_thread.py`.
> Reply / DM fallback are DeliverFlow's named edges `anchor` → `thread` →[rejected] `fallback` → `dm`; before falling back, `fallback` checks DM same-text dedup once more (two identical texts on one recalled anchor DM once); a running receipt with a thread only matches the same thread. Flow: `notify-flow.md`.

## Path

1. **The bot records the source thread**: `turnintake.gate` starts with `RT.WithOrigin(executor, RT.from_event(ev, bot_id))`, so every capability call of the turn
   (model via ConfirmGate, code fallback when Qwen is down, escalation lookups) carries `origin = {bot, message_id, thread_id, root_id, chat_id}`.
   **One-on-one chats only** (the family can see groups; deals go to Alex only); if the message says 「私信我 / 单独发我 / 发我私信」 ("DM me") → `{bot, dm: True}`
   (`replyto.wants_dm` / `is_dm`, per sentence, the last statement wins, negations like 「别私信我」 don't count; a still-running job for the same question switches to DM too). The doctor's stopgap answer already replies in the thread (`doctor.run` reply_in_thread) and its lookups don't touch deals (`READ_ALLOW`).
2. **Executor**: `execute(..., origin=)` → `Context.origin`; ⛔ not in the argument hash (replaying a request_id from another thread is the same request).
   The wrapper passes it only to executors marked `accepts_origin = True` (no extra argument for test doubles / MagicMock).
3. **Capabilities that start background jobs record it**: `deals.search` → `live.start(reply_to=ctx.origin)` → `reply_to` in job record `deals/live/<job id>.json`
   (validated by `replyto.clean`; bad format = not recorded). Same question already running (not yet pushing) → switch to the thread asked now / back to DM if he says so,
   only for a message received later (`origin.ts` = event recv_ts, last of a merged batch `last_recv_ts`; stored as `reply_ts`, also for new "DM me" jobs; ⛔ replayed old messages don't overwrite); a job already pushing isn't changed.
   "Same place" = `replyto.same_topic` (compare thread ids if both have one, else message / root).
   View `live.where_to`: here → `in_thread`, the answer says it will be posted in this thread (`gate.THREAD_WORDS`); other (pushed to another thread he asked in earlier) → `other_topic` (`OTHER_WORDS`);
   dm (no thread / reply rejected, `delivered_via = dm`) says DM as before.
   In the first two, a model claiming "I'll DM you" is rejected by the exit gate (`gate.DM_SAY_RE`), as is a wrong destination (`gate.WHERE_BAN`).
4. **Push as a reply**: the job (at most `RUNNING_MAX_S` = 30 minutes) re-reads its record under the lock in `begin_push`; with `reply_to` →
   `push(..., reply_to=)` → `notifyclient.push` → `notify.owner_push` param `reply_to` (JSON) → `notifyfeishu.deliver`:
   the copy that would DM Alex becomes `reply_in_thread` under his message (card first, text if rejected); long-body continuations hang in that reply's thread.
   `notifyclient.push(result=)` returns deliveries; the job records `delivered_via` (thread / dm / unknown: timeout without a list = destination unknown, ⛔ don't call it DM);
   a same-thread dedup hit counts as thread, but if the earlier one wasn't confirmed (dedup_status ≠ succeeded) this one is unknown too.

## Failure semantics

- Before replying, `replyto.check_anchor`: reply only if the original was sent by Alex (open_id under this bot app), in the recorded chat, and the chat is one-on-one;
  otherwise / unreadable → DM as before with `thread_error` (`reply_to` is a capability argument, ⛔ Alex-only results must not land in a group or with others).
- At most `THREAD_TRIES = 2` per target, `THREAD_RETRY_S` apart, **same uuid key** (Feishu dedups by uuid for 1 hour, so retries don't duplicate).
- Explicitly rejected every time (original recalled / bot not in chat, nothing sent) → DM, delivery records `via = dm(thread-fallback)` and `thread_error`.
- Any network error (the reply may have landed) → `NotifyUnknown`, ⛔ no DM on top (push recorded unknown; deals answers "not confirmed delivered");
  after a card timeout only the same card is retried, ⛔ no text fallback (another uuid would add a message); text exit timeouts aren't retried (it splits / degrades itself, each part with its uuid).
- 24-hour same-text dedup only for the same place (`notify._same_place`: a new anchor in the same thread counts; a previous DM fallback counts as DM);
  when no reply would happen (verbatim forward / dedicated group / group topic / with images / bot mismatch, all decided by `thread_target`) dedup ignores `reply_to`.
- After replying, `replyto.read_back` reads by id: chat matches; thread ids must be equal if both exist, parent / root is checked only when the read-back has none;
  else `verify_push` fails = unknown, ⛔ no rerun.
- Routed as before (reason in `thread_error`): thread belongs to another bot (deals are sent by Elsa, which can't reply in the system bot's thread) /
  with images / verbatim forwards / group-topic categories (`feishu_to = group`, also no reply when the group falls back to DM).
- Known limit: the system bot sends by union_id; without `alex_open_id`, `check_anchor` can't recognize Alex → always DM (deals are sent by Elsa, unaffected).

## Immediate replies

The bot's in-turn reply is already `reply_text(mid, in_thread=True)` (`bot.say`); "searching" is said only after `live.start` returns started
(only after a successful spawn; otherwise error, said honestly, `deals-live.md`).

## Off-the-shelf evaluation

- Candidates: Feishu's reply API (`reply_in_thread` + 1-hour `uuid` dedup), already wrapped in `connectors/feishu.py` (`reply_card` / `reply_text`);
  patching the thread's root card needs a bot-sent card, but Alex's question is his own message.
- Maintenance: official API, wrapped and tested here; license: no third-party code; security: existing bot credentials, original verified as Alex's one-on-one before replying.
- Decision: use the reply API; only add the wiring "record the thread → carry it to the push".

## Source of truth and periodic checks

- Truth = the Feishu thread itself (read back by id); `reply_to` / `reply_ts` / `delivered_via` in the job record only register the destination.
- Nothing periodic: every push is checked on the spot (`check_anchor` before, `read_back` after).

## Deriving facts that change

- Thread / message ids come from the current event, ⛔ not cached; where Alex asked later and whether he said DM are ordered by receive time (`origin.ts`).

## Agent fallback

- No model: the destination is decided by code. Answer text is built by `gate.live_text`; a model stating the wrong destination is rejected and replaced.

## Change / failure handling

- Feishu API changes (rejection codes, read-back fields): every rejected reply falls back to DM with `thread_error`, a read-back mismatch is unknown ⛔ no resend; see the 「私信 …」 (DM) lines in `deals/live.log`.
- Other background jobs (e.g. buy planning `deals.buy`) wanting the original thread: record `ctx.origin` the same way and push with `reply_to`.
