# Gmail watcher

## Access
Gmail API OAuth in production needs a homepage / privacy policy + domain verification, which is not practical →
**app-specific password over IMAP** (imap.gmail.com:993). The password lives in the NAS secret table
`gmail.app_password` and is read into memory via `secretstore.load_store().get_value`; ⛔ never in argv / logs /
exception text. The OAuth project is kept as a fallback.

## Flow (`services/gmail_watch/watch.py`, server cron `*/10`)
1. `imapfetch.connect` → `select_inbox` (readonly) → UID > last_uid. The first run only records a baseline UID.
2. Per mail: fetch headers first (`BODY.PEEK[HEADER.FIELDS]`), dedup by Message-ID, then fetch body / image attachments.
3. Code computes hints: child lists (domain suffix / address), keywords, known orgs, prior correspondence in Sent
   (`has_sent_to`, cached per address), `List-Unsubscribe`. Hints + body go to the model, which returns JSON:
   `kind ad|action|info`, `child_related`, title / org / summary / key / todo / deadline / links / calendar / images.
4. `need_search=true` (sender not on a list) → code searches SearXNG by **sender domain** and re-judges with the
   results (⛔ the query never contains subject / body / family names; consultation is offline, `consult_web=False`).
5. `ad` from a non-listed sender → not pushed, marked seen. A listed sender judged as an ad is still pushed, with a
   "suspected ad" title prefix.
6. Calendar (`calendar_decision`): child-related + `create`/`high` + valid title / date / start time + date within
   400 days from today → `calendar.create_event` (executor with request_id, dedup before write, read-back in the
   capability). Event key `title+date` is stored so the same event is not recreated; an unknown result is recorded and
   never retried. Otherwise the push suggests adding it to the family calendar (not written, needs confirmation).
   Family days: `school-family-day.md`.
7. Push via `notify.owner_push`: school → `gmail.child` (recipient `group`, the EXS group) / extracurricular →
   `gmail.course` (recipient `course`, the courses group); posted directly to the group with read-back, no DM; routing
   in `gmail-child-routing.md`. Everything else (including unclassifiable) → `gmail` + `to=alex`. Sections: from /
   what it says / key points / deadline / your to-do / links / calendar.
8. Muting: order `[mute]` (fixed addresses / domains / display names; recorded as skipped_mute, no model call) →
   child lists → agent. `[[preference]]` texts go into the prompt; the model returns verdict push/quiet,
   quiet → skipped_routine; `[preference_exceptions]` keyword hits always push (override the model). `[[expect]]`
   weekly reminder: no mail from the domain on the expected day → push Alex once after 7:00 on the reminder day.
9. Klasso notification dedup across sources: applies only to mail from the Klasso domain with a message / post link
   in the text or HTML. Only **conversation messages** are matched one-by-one against klasso-watch's `seen.json`
   (`klasso_evidence`). All of these must hold:
   ① klasso-watch completed a full run after the mail (`ok_ts` ≥ Date+60s: run fully pushed, no backlog, no shell
   page; or per-conversation `conv_ok`), and neighbouring messages, if any, are recorded;
   ② `msg_seen` has `sent:<conv>|<person>|<createDate>` with createDate in [Date−10s, Date+5s], not before the ledger
   start `unpushed_since`, and not in `unpushed` (blocked by self-check / not pushed as this item / silently recorded /
   only partially pushed);
   ③ it is the only message in that conversation within ±60 s of the mail (including `unpushed`), else ambiguous;
   ④ no "You:" blind run (a parent's reply turns the preview into "You:" and the run skips opening it) could hide a
   message near the mail (`blind_ts`): reject if skip time ≥ Date−120s and the previous full run < Date+120s, or if
   the ledger is missing; not per conversation (prefer the fallback). klasso-watch keeps 500 runs; truncated ones
   move `unpushed_since`. Each piece of evidence covers one mail only (`ss_claimed`).
   Posts are recognized from the processing record (`mail_seen`); items without an id are not matched.
   Matched → `skipped_klasso`, body not pushed; calendar still judged, and the result / suggestion is added to the
   group as one line (unsent lines are stored in `notes`, retried each run, exit 1).
   Unmatched within `grace_min` (60) → summary stored in `defer` (counts as seen; images copied to
   `gmail/defer/<rid>/`; calendar params stored, not written yet, no deadline reminder yet). Still unmatched after
   the grace period → write the calendar (not if the event date has passed) and push once as a fallback (note in
   `klasso-watch-click.md`); on failure retry next run. Post-grace calendar writes / notes are persisted first;
   stable request_ids make a crash replay through the executor.

## Failures
- Model unavailable: no push, UID not advanced, exit 1; the same mail is retried next run.
- Login rejected: one `klasso.ops` reminder to Alex (with `bin/gideon secret put gmail.app_password --from-file …`);
  the flag is cleared after login recovers. 2 consecutive runs unable to read → alert once a day.
- UIDVALIDITY changed: backfill `SINCE baseline_days`, only mails received after (last successful read − 1h), then
  dedup by Message-ID.
- Mail gone when fetched: `gmail-gone.md`.

## Out of scope
- **Reply / send** (gmail.send_reply: executor + ConfirmGate + request_id + Sent read-back) is separate work.
- Thread-level "summarize only what's new": dedup is per Message-ID (new mail has a new Message-ID); thread context
  is not fed to the model.

## Off-the-shelf evaluation
Gmail API OAuth (7-day testing tokens, verification) and imapclient / n8n / Zapier (new dependency or mail handed to
a third party) were rejected. Decision: thin stdlib imaplib + email wrapper (readonly select + BODY.PEEK never
modifies the mailbox), reusing the runner, notify.owner_push and calendar.create_event.

## Source of truth / periodic checks
- Truth: the Gmail inbox (IMAP); lists in `config/gmail_watch.toml` (owner gideon-dev); secret `gmail.app_password`.
  State `~/.local/state/gideon/gmail/seen.json` is only a dedup cache; losing it rebuilds the baseline (no re-push).
- service-health watches cron `gmail-watch` (max_silence 2h); lists are extended by hand for new orgs.

## Facts that change
- "Today" / in-window dates are computed by code (date.today() in America/Vancouver); the model only returns dates
  from the text. Relative phrases (tomorrow / next Tuesday) are resolved by the model against the today given in the
  prompt, then code checks the date is within [today, +400 days] before writing the calendar.

## Agent fallback
- Registered as `gmail-watch` in `config/agent_uses.toml`: model unavailable / invalid output → no push, UID not
  advanced, retry next run; unknown kind → info (prefer pushing); calendar create failing the code gate → suggestion.

## What may change / failure handling
- App password deleted / changed → login rejected → one ops reminder with the re-store command. IMAP policy change →
  alert after 2 unreadable runs; OAuth remains an option.
- Mail surge: at most `max_per_run` per run, rest next run; sizing in `local-model-eval.md`.
- Wrong calendar write: request_id idempotency + dedup; fix with calendar.delete_event / update_event.
- Dev / dispatch sessions default to dry-run; `--real` (or cron, which lacks the env var) runs for real.

## Follow-ups
- `imapfetch.parse_body`: if the plain text is a placeholder ("best viewed in HTML" / "view in browser") or under 1/4
  of the HTML-to-text length, use the HTML-to-text.
- `watch.web_real` goes through `gideon.connectors.web.web_search` (local_llm); any failure returns '' (less context,
  never crashes the run).
- Date check gate: `gmail-datecheck.md`.
