# Schedule-change mail: compare with the family calendar with a thinking tier, then a confirmation card

> The iCloud calendar 「家庭出行」 (family trips) is the only source of truth. On mail that changes the schedule (teacher vacation / classes resume / time change / doctor appointment etc.),
> a thinking tier compares it with the family calendar to compute the real difference, Elsa DMs Alex a confirmation card on Feishu, and after confirmation it is written and read back; ask when unsure, don't guess, don't bother him with non-schedule mail.

## Motivating case

A teacher's mail announced a winter break as a date range and never named one Saturday inside it; `convo-cal` cancelled only one class, and the other stayed in the calendar.
This feature finds the weekly class series in iCloud, expands the break range and produces the exact "cancel <date> <time> 『class』" difference and card.

## Flow (criteria `services/gmail_watch/caldiff.py`; graph `caldiff_flow.py` + confirmation thread `caldiff_cards.py`, hooked into `gmail-watch` and `feishu-bot`)

1. **Code prefilter (`is_schedule_candidate`)**:
   - skip `ignore_domains` (Amazon / Uber / Examplebroker / PayPower / couriers and other purely transactional domains; the child list wins).
   - both a **schedule entity word** (child list / school / teacher / course / doctor / clinic / appointment; ASCII words need letter boundaries so `art` doesn't hit `start`) and a **change word** (vacation / no class / resume / cancel / time change / make-up / appointment) must hit.
   - non-schedule mail returns `skip`: no model call, no calendar query, no bother.
2. **Read the family calendar (`fetch_calendar`)**:
   - executor read-only `calendar.events` (in 62-day chunks, 90 days by default), skipping `gideon-schoolday-*` (owned by `calendar.school_day_sync`), grouped by uid into short-numbered summaries `[S1]` etc.
   - if the mail mentions a date beyond the window, extend to it (+7 days, at most 365) before diffing.
3. **Thinking-tier extraction (`extract_real`)**:
   - `gideon.agents.runner.run_agent` (standard chain Qwen → Codex → Claude, `think="high"`, `consult_web=False`), registered as `gmail-caldiff` in `config/agent_uses.toml`.
   - against the calendar summary it outputs `cancel_range` / `cancel` / `move` / `add` and `questions`, each with a verbatim `quote` from the mail and `confidence`.
4. **Deterministic diff and anti-fabrication gate (`diff_calendar`)**:
   - each change must pass: `confidence == "high"`, `quote` verbatim in the mail, dates / range boundaries (modifier weekday names stripped to avoid wrong expansion) / times (including old/new pairs) checkable in the text, single-day cancels state no class / cancellation explicitly, and exactly one calendar entry matches that is not `gideon-schoolday-*`.
   - dates already in the calendar (including ones `gmail-watch` just created from the same mail), already cancelled or past are skipped silently; anything failing the gate or ambiguous goes to `questions` (no guessing, no write action).
   - no difference and no question → `skip`, no card.
5. **Feishu confirmation card (= the generic decision node thread)**:
   - with differences or questions → thread `caldiff:<proposal id>` (NAS PG checkpoint), Elsa DMs Alex (`gmail.private`) a Lark v1 interactive card (one block per change, at most 20, the rest go to `questions`,
     so what is visible = what is executed): executable actions carry 「✅ 确认写入日历」 (confirm write) / 「❌ 忽略」 (ignore), question-only ones 「✓ 知道了」 (got it).
   - error getting credentials / token before sending, or an explicit API rejection → retry (thread deleted, `gmail-watch` retries at most 3 times); unknown network result → unknown, ⛔ no resend.
6. **Confirmed write, readback and crash resume (`feishu-bot`)**: Alex only; claim = thread lock + consume this one interrupt (double taps / redelivery write nothing twice); expired ones don't run;
   check executor receipts first (replay by the original rid if present), else pre-write check against the live calendar for that day (`add` dedup, `cancel`/`move` match `expected_start`/`expected_end`/`expected_summary` strictly by `recurrence_id`),
   then write one by one through the executor with readback, and update to a result card. A process dying mid-write → `recover_caldiff` at startup continues from the checkpoint.
   - flow diagram, nodes and differences from the old file state machine: `gmail-caldiff-flow.md`. Course-provider mail goes to the course-change subgraph first (`course-change.md`; certain changes applied directly + notice afterwards),
     and dates matching that course get no second confirmation card.
   - Klasso grace-period (`pending`) mail is first saved as a deferred record; `cal_diff` reruns with the real `already_created` after `resolve_deferred` has written `pend_cal`.
   - Known cross-domain edge: the pre-write check and the `calendar.*` write currently read twice (the write belongs to `gideon-calendar`); conditional writes (`expected_etag` / expected fields) are to be added there.

## Off-the-shelf evaluation

- Candidate 1: Gmail / Apple Intelligence / Google Calendar "create events from mail". Maintenance: Google / Apple; license: terms of service; security: mail bodies go to a third-party cloud, only flights / bookings supported, no comparison with the iCloud 「家庭出行」 calendar, no break-range expansion or Feishu confirmation → unusable.
- Candidate 2: Zapier / Make / n8n + LLM nodes. Maintenance: commercial / community; license: paid / Sustainable Use License; security: mail and family schedules go to a third party or a new resident service, duplicating runner / executor / readback / Feishu connection → not worth it.
- Conclusion: build it (on top of `gmail-watch`'s read-only IMAP and `datecheck.source_dates`, executor `calendar.*` with readback, `agents.runner`, the `feishu-bot` connection and `notifyfeishu` targets); no new resident process or dependency.

## Source of truth and periodic checks

- Only truth = the iCloud 「家庭出行」 calendar + the original Gmail; config `[schedule_diff]` in `config/gmail_watch.toml` (owner `gideon-dev`).
- Pending confirmations = PG threads `caldiff:*` (valid 7 days); the old `~/.local/state/gideon/gmail/caldiff_proposals.json` is read-only since the graph migration (to know "sent"); losing it does not affect the calendar truth.
- Checks: `service-health` watches `gmail-watch` (cron every 10 min) and `feishu-bot` (pm2).

## Deriving changing facts

- "Today" and the valid window are computed in code in `America/Vancouver` (`date.today()`); relative and yearless dates in mail go through `datecheck.source_dates` from the send date; calendar arrangements (class weekday, cancelled / moved) are read live from the iCloud family calendar each time, ⛔ no cached timetable.

## Agent fallback

- Registered as `gmail-caldiff`: the standard `agents.runner` chain (Qwen `think="high"` → Codex → Claude, `consult_web=False`); total failure or calendar read failure returns `retry` (at most 3, not blocking later mail), never writes the calendar on its own; model output failing the quote / nearby-date / time / unique-target gates goes to `questions` for Alex.

## What may change / failure handling

- A new provider / clinic whose wording misses the prefilter: add `entity_keywords` / `change_keywords` under `[schedule_diff]` in `config/gmail_watch.toml`, no code change.
- Calendar edited by hand before confirmation: the pre-write check (`_preflight_check`) compares `expected_start` / `expected_end` / `expected_summary`, refuses to overwrite and says so on the card.
- Crash mid-write: `recover_caldiff` at `feishu-bot` startup resumes threads that were tapped but unfinished (existing receipts replay by their `request_id`, ⛔ never redone) and updates the result card.

## Replay acceptance

```bash
bin/gideon-python services/gmail_watch/caldiff.py --imap-uid <uid> --today <YYYY-MM-DD> [--calendar-json snapshot.json] [--course] [--real]
```

## The known list from the entry graph

Teacher mail run through the entry graph carries `known`: calendar changes Gideon made itself (into the calendar summary, ⛔ not external changes) + dates the conversation calendar already handled + their keywords; `drop_handled_days` removes only same-day changes matching the keywords, and questions whose dates are all handled. See `msg-entry.md`.
