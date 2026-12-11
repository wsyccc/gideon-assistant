# Schedule changes in conversations -> keep the family calendar in sync

> For anyone changing `services/convo_cal/`, `config/convo_cal.toml` or `convo_spool`. Criteria: `core.py` header + tests; this page: why and boundaries.

## Why
Cancellations and reschedules that teachers / organisations announce by email or Klasso are judged **over the whole
exchange** and applied to the family calendar automatically: decided unilaterally by the counterpart -> apply (recurring
lessons via `cancel_occurrence` / `move_occurrence`); proposed by us with no reply / still going back and forth -> do not
write (pending); counterpart agrees, or they propose and we accept -> write, and keep following later changes; after a
change, send one plain-language notice; when unsure, do not write, ask once.
Example: a teacher announces a lesson is rescheduled -> cancelled; Alex proposes a time, no reply -> nothing written; she confirms -> make-up created.

## Flow (`watch.py`, server cron `5-59/10`)
1. **Whole exchange**: Gmail = for each counterpart address, search `[Gmail]/All Mail` (readonly) with
   `X-GM-RAW "from:A OR to:A newer_than:Nd"`, assemble threads by `X-GM-THRID` (sent + received), strip quotes
   (`On … wrote:` / iPhone Chinese 「在 … 写道:」 / `>`); alex@example.com = us, the counterpart address = them, anything else unknown.
   Klasso = klasso-watch spools each conversation it read (`convo_spool`) into `<state>/convo_cal/klasso/<cid>.json`
   (never raises). Senders by person id only (`sender_id`): in `[klasso] self_ids` = us; not in it, with a registered
   teacher's display name (`contact.klasso_names`) not resembling us (`self_names`) = them; anything else = uncertain
   (gate refuses to write; log suggests candidate ids). Times = createDate in local time; files idle 60 days are
   deleted. The signature includes each message's side, so registering `self_ids` triggers a re-judge.
2. **No model call when unchanged**: signature = message ids + body lengths; unchanged and no failed retry / pending note -> skip.
3. **Model**: `run_agent(tier="review", think="xhigh")` (reasoning tier, Qwen -> Codex -> Claude) returns `items`: kind
   (cancel / move / new), status (confirmed / pending / withdrawn / unsure), basis (announced / agreed), the message
   numbers of proposal / settlement, verbatim quote, date and time, replaces.
4. **Code gate `core.gate`**: an announced item's message must come from them and cannot be a new lesson (new activities
   they broadcast belong to gmail-watch / klasso-watch); agreed = proposal first, acceptance later, from different sides;
   the quote appears in that message; the date lies in [today, +`window_days`] and the month/day appears in the cited
   messages (no year -> the year closest to the send date); the new clock time appears in those messages (the Chinese
   clock-time regex must not consume ASCII colons: "1:45 PM" once yielded a spurious 01:45). Fails -> no write, ask once
   (once per cause; new messages in the thread trigger a re-judge). All dates in the past -> silently recorded as `past`;
   structurally not ours (new activities they announce, cancellations / moves from counterparts without registered
   keywords, `core.not_ours`) -> silently recorded as `skip`, no question (Klasso broadcasts a lot and questions would
   flood the school group; each watcher already pushed the original).
5. **Find the target `core.plan`**: cancel / move only search events whose title contains the counterpart's `keywords`,
   by the original date (+ original time), and edit only a unique match; never touch `gideon-schoolday-*`. Recurring =
   has a recurrence_id, or the same uid appears on other days within a week (read target date +/-7 days). cancel / move
   always re-read the whole [today, +`window_days`] range (calendar.events in <= 62-day chunks, only for gated confirmed
   items) and judge on the merge: an instance moved far away earlier keeps its original-date recurrence_id, and looking
   at one week only would misreport "moved then cancelled" as already done. A failed wide read skips this round; the
   merge dedupe key includes recurrence_id (two occurrences moved to the same time each keep a copy); moves into the
   past or out of the window are not followed; occurrences always map recurrence_id to local time; entries without a
   recurrence_id are edited only if Gideon created them; already at the new time = already.
   new: replaces something we created -> `update_event`; same day, same keyword, same start = already; overlapping with
   a different start -> ask; else `create_event` (`new_title` / `duration_min` / inherited location, with `force_new`:
   the capability's +/-1 day fuzzy-name duplicate check would collide a Friday make-up with the Saturday regular lesson,
   so dedupe relies on the same-day check here).
6. **Write**: through the executor with a request_id derived only from event identity (`convo-cancel-<uid hash>-<occurrence>`
   etc.; the same change seen via Gmail and Klasso replays), read-back inside the capability. succeeded / already: no
   further action; unknown: never re-run, ask once; failed -> `-r2`, `-r3`, always reported on the 3rd try, then no more
   writes. After a write: invalidate the calendar cache, record it in the thread `note` and persist.
7. **Notify**: a `note` with changes / questions -> one message (changed -> unsure -> still waiting); course ->
   `gmail.course` (the course-notice group), school -> `school` (the family school group); a crash midway is reported
   next round; undeliverable -> `outbox` with the same request_id, exit 1. Gmail notices carry the counterpart's latest
   address / Message-ID / subject (`watch.mail_meta`) -> `notify_ctx.mail`, so "reply for me" continues that thread.
   Pending-only sends nothing. A calendar read failure skips only that item (no signature, re-judged next round).

## Division of labour with other calendar writers
School-day blocks = `calendar.school_day_sync` (never touched); unilaterally announced new activities = gmail-watch /
klasso-watch. This service handles only cancel / move of existing events and **mutually agreed** new lessons; the
same-day and fuzzy-name duplicate checks keep the two from double-creating.

## Boundaries / not done
- `[klasso] self_ids` is **not yet registered**, so Klasso agreed items are asked, not written, until the log's "looks
  like us but person id … not registered" is verified. Unregistered teachers have no keywords -> ignored (add a `[[contact]]`).
- withdrawn is not auto-reverted; cancelling a one-off is not a delete; both only ask. Adding a teacher = one config entry.

## Reuse evaluation
Gmail "events from email" (flights / orders only, no iCloud), Zapier / Make + LLM (paid, family data to third parties),
self-hosted n8n (new service duplicating runner / executor) were rejected. Built on imapfetch, datecheck, runner,
executor calendar capabilities and notify routing: no new dependencies, criteria in a code gate.

## Source of truth / inference / fallback
- Truth = the exchanges + the iCloud family calendar; `~/.local/state/gideon/convo_cal/state.json` is only an
  idempotency record (lost -> re-judge; written items show up as already). service-health watches cron `convo-cal` (max_silence 2h).
- "Today" in America/Vancouver; dates found by datecheck (relative phrases from the send date); tzdata, no hard-coded offset.
- `convo-cal` in `config/agent_uses.toml`: all tiers fail / invalid output -> no signature, no write, no push, exit 1,
  re-judged next round. Model status is only a candidate; the code gate decides.

## Future changes / failure handling
Wrong write: fix with `update_event` / `move_occurrence` (same request_id replays, no rewrite). Gmail unreadable: this
round exits 1, Klasso continues. Replay: `bin/gideon-python services/convo_cal/watch.py --only gmail:<thread id> [--today YYYY-MM-DD]`
(dev sessions default to dry-run; `--real` writes for real).
