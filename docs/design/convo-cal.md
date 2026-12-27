# Schedule changes in conversations -> keep the family calendar in sync

> For anyone changing `services/convo_cal/`, `config/convo_cal.toml` or klasso-watch's `convo_spool`. Detailed criteria: `core.py` header + tests; this page: why and boundaries; the two graphs and notification duties: `convo-cal-flow.md`.

## Why
Cancellations and reschedules announced by email or Klasso are judged **over the whole exchange** and applied to the
family calendar: decided by the counterpart -> apply (recurring lessons via `cancel_occurrence` / `move_occurrence`);
our proposal unanswered or still under discussion -> don't write (pending); agreed by both -> write and follow later
changes; then one plain-language notice; when unsure, ask once.
Example: a teacher announces a lesson is rescheduled -> cancelled; Alex proposes a time, no reply -> nothing written; she confirms -> make-up created.

## Flow (`watch.py`, server cron `5-59/10`)
1. **Whole exchange**: Gmail = for each counterpart address, search `[Gmail]/All Mail` (readonly) with
   `X-GM-RAW "from:A OR to:A newer_than:Nd"`, assemble threads by `X-GM-THRID` (sent + received), strip quotes
   (`On … wrote:` / iPhone Chinese 「在 … 写道:」 / `>`); alex@example.com = us, the counterpart address = them, anything else unknown.
   Klasso = each round klasso-watch spools the conversations it read (`convo_spool`) into `<state>/convo_cal/klasso/<cid>.json`
   (no rewrite if unchanged, failures redelivered next round, never raises). Senders by person id only (`sender_id`): in `[klasso] self_ids` = us,
   in some `[[contact]]`'s `klasso_ids` = them, anything else (including a renamed account posing as a teacher) uncertain
   (gate refuses to write; log suggests ids). Times = createDate in local time; files idle 60 days are
   deleted. The signature includes each message's side, so registering ids triggers a re-judge.
2. **No model call when unchanged**: signature = message ids + body hashes + sender; unchanged and no failed retry / pending note -> skip.
3. **Model**: `run_agent(tier="review", think="xhigh")` (reasoning tier, Qwen -> Codex -> Claude) returns `items`: kind
   (cancel / move / new), status (confirmed / pending / withdrawn / unsure), basis (announced / agreed), the message
   numbers of proposal / settlement, verbatim quote, date and time, replaces.
4. **Code gate `core.gate`**: an announced item's message must come from them and cannot be a new lesson (new activities
   they broadcast belong to gmail-watch / klasso-watch); agreed = proposal first, acceptance later, from different sides;
   the quote appears in that message; the date lies in [today, +`window_days`] and the month/day appears in the cited
   messages (no year -> closest to the send date); the new clock time appears in those messages (the Chinese
   clock-time regex must not consume ASCII colons). Fails -> no write, ask once
   (once per cause; new messages in the thread trigger a re-judge). All dates in the past -> silently recorded as `past`;
   structurally not ours (new activities they announce, cancellations / moves from counterparts without registered
   keywords, `core.not_ours`) -> silently recorded as `skip`, no question (Klasso broadcasts a lot and questions would
   flood the EXS group; each watcher already pushed the original).
5. **Find the target `core.plan`**: cancel / move only search events whose title contains the counterpart's `keywords`,
   by the original date (+ original time), and edit only a unique match; ⛔ never touch `gideon-schoolday-*`. Recurring =
   has a recurrence_id, or the same uid appears on other days within a week (read target date +/-7 days). cancel / move
   also read from two months back to the end of the editable window (in chunks) and judge on the merge: an occurrence moved away
   earlier keeps its original-date recurrence_id; a failed wide read skips this round; the merge dedupe key includes
   recurrence_id; occurrences always map recurrence_id to local time; entries without a recurrence_id are edited only if
   Gideon created them; all candidates already at the new time = already, other candidates too = ask; a cancel with no match
   (not deleted by this service) or an occurrence moved into the past → ask, ⛔ never record already.
   new: first `convo-replace.md` (already at the new time = already, a move = replace); replaces something we created -> `update_event`; same day, same keyword, overlapping -> ask;
   else `create_event` (`new_title` / `duration_min` / inherited location, with `force_new`:
   the capability's +/-1 day fuzzy-name duplicate check would collide with a regular lesson the next day,
   so dedupe relies on the same-day check here). New lessons check conflicts first; a clash is settled on a card (`course-conflict.md`).

6. **Write**: through the executor with a request_id derived only from event identity (`convo-cancel-<uid hash>-<occurrence>`
   etc.; the same change seen via Gmail and Klasso replays), read-back inside the capability. succeeded / already: no
   further action; unknown: ⛔ never re-run, ask once; failed -> `-r2`, `-r3`, always reported on the 3rd try, then no more
   writes. After a write: invalidate the calendar cache, record it in the thread `note` and persist.
7. **Notify** (composed via the entry graph, `msg-entry.md`): a `note` with changes / questions -> one message (changed -> unsure -> still waiting); course ->
   `gmail.course` (the course-notice group 「Mia课程通知」), school -> `school` (the 「EXS」 group); a crash midway is reported
   next round; undeliverable -> `outbox` with the same request_id, exit 1. Gmail notices carry the counterpart's latest
   address / Message-ID / subject (`watch.mail_meta`, stored in the outbox and resent with it) -> `notify_ctx.mail`, so "reply for me" continues that thread.
   Pending-only sends nothing. A calendar read failure skips only that item (no signature, re-judged next round). New teacher messages in a Klasso conversation wait for klasso-watch's combined message of that round (`msg-entry-klasso.md`).

## Division of labour with other calendar writers
School-day blocks = `calendar.school_day_sync` (never touched); announced new activities = gmail-watch / klasso-watch.
This service only cancels / moves events and adds **mutually agreed** lessons; same-day and fuzzy-name checks prevent doubles.

## Boundaries / not done
- Klasso sides are told apart by person id (`[klasso] self_ids` / contact `klasso_ids`); **none are registered yet** → everyone is uncertain, agreed items are asked, not written;
  after we send a message the log prints the unregistered "looks like us" id to add to `self_ids`. Teachers without `klasso_ids` have no keywords: nothing written or asked.
- withdrawn is not auto-reverted; cancelling a one-off is not a delete; both only ask. Only Gmail addresses registered in `[[contact]]` are read; adding a teacher = one config entry.

## Reuse evaluation
Gmail "events from email", Zapier / Make + LLM and self-hosted n8n were rejected; built on imapfetch, datecheck, runner, executor capabilities and notify routing, no new dependencies.

## Source of truth / inference / fallback
- Truth = the exchanges + the iCloud family calendar; `~/.local/state/gideon/convo_cal/state.json` is only an
  idempotency record (lost -> re-judge; written items show up as already). service-health watches cron `convo-cal` (max_silence 2h).
- "Today" in America/Vancouver; dates found by datecheck (relative phrases from the send date); tzdata, no hard-coded offset.
- `convo-cal` in `config/agent_uses.toml`: all tiers fail / invalid output -> no signature, no write, no push, exit 1,
  re-judged next round. Model status is only a candidate; the code gate decides.

## Future changes / failure handling
Wrong write: fix with `update_event` / `move_occurrence`. Gmail unreadable: exit 1, Klasso continues.
Replay: `services/convo_cal/watch.py --only gmail:<thread id>` (dry-run in dev; `--real` writes).
