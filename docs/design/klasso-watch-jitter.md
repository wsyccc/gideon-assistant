# Klasso watcher: no alert on one-run API jitter; web-fallback empty shells never reach the family

> Part of feature card `klasso-watch` (main doc `klasso-watch.md`, API scheme `klasso-watch-api.md`); the same rules on the search side are in `school-search.md`.

## Problem

- When Klasso was slow, neither the API response nor the right pane arrived within a fixed 2.5 s wait; the web fallback captured only the pane title "Messages", pushed it to the family as "Klasso message (no body)" and alerted at once, although nothing was new. The API itself was fine: slowness + a fixed short wait.
- The real right pane starts with "Messages" + participants (6 blocks) before the first message header.

## Fetching: wait in conditional stages

- After opening a conversation, wait for "an API response for this conversation that arrived after opening" (counting responses per conversation, ⛔ never counting the stale response from the panel's auto-open; without Network, wait for "right pane has a message"),
  then after 2.5 s wait in stages per `CONV_API_WAITS` (2 / 2 / 3 s), stopping as soon as it arrives. If nothing new arrives: only the conversation auto-opened by the panel (the page cache does not re-request) uses the panel's copy, with a note;
  every other conversation counts as API not read (opening a non-auto-opened conversation triggers a new request within 2.5 s).
- Seeing the same conversation id twice in one run = the click did not navigate (URL still on the previous conversation): treated as not opened, signature not recorded (reopened next run),
  `conv_unopened` keeps this run's `ok_ts` from advancing. List-item DOM has no conversation id, so the target cannot be identified before clicking.
- Clicking by preview, per-conversation complete round `conv_ok`, stuck-ok_ts alert -> `klasso-watch-click.md`.
- Each time all arrived response bodies are fetched (⛔ a 40-body cap would leave this conversation's responses for later); `cdp.net_bodies` does not count a body-fetch error as fetched: failures before `loadingFinished` do not count,
  after it at most `BODY_TRIES` attempts; transport failures (`loadingFailed`) are not retried.
- API not read -> `api_note` in watch.log: seconds waited, ss2_gql responses captured, unparseable single-conversation responses (= shape changed). Check it first.

## Web fallback: no recognisable message = empty shell

- No message with a "sender |time" header recognised (`strip_shell` left no message segment) = empty shell: not pushed, not marked seen, signature not advanced (re-fetched next run);
  after `SHELL_ALERT_AFTER` consecutive runs the owner is alerted; an API read of that conversation clears the shell counter. Header date parts recognised: "Yesterday at / Sat at / 10/20/2026 at / Nov 7, 2026 / Nov 7 at".
- Pane title / conversation name before the first header (`drop_preamble`) is not a content block; the remaining text has no title line, so `content_hash` no longer skips the first line (`titled=False`).
  When the whole thing is very short ("Thanks!") fallback blocks hash only the body, not the header (⛔ otherwise "Yesterday" turning into a date makes a new block); the in-page JS header regex used for image attribution recognises the same formats.
- Real messages not pushed this run are covered by gmail's Klasso notification email fallback (this run's `api_fail` -> `ok_ts` does not advance, so gmail does not trust this run).

## Alerts: 2 consecutive runs, one per kind per day

- Conversation API (`api_fail_rounds`) and feed API (`feed_api_fails`) alert only after `API_FAIL_ALERT_AFTER` (= 2) consecutive runs and reset on recovery; a run that opened no conversation leaves the counter unchanged.
- "API unreadable" from the watcher and from `school.klasso_search` is one kind: `ops_alert_once` shares `~/.local/state/gideon/klasso/ops_alerted.json`,
  at most one push per day (merged ones are recorded as merged). Record first, then push (rolled back if the push fails); only later dates count; a ledger write failure never breaks the run. The alert says who triggered it (scheduled run / request_id + actor).
- Each attempt gets its own request_id (`…-{day}-r{consecutive runs}`, search `…-s{count}-{time}`), so after a failed push is rolled back the next attempt really resends (a fixed id would be replayed by the executor).

## Search false alarm: full text is markdown, preview is plain text

- Cause: a bolded word in an announcement made "whole preview is in the full text" fail, so it was reported missing.
- **Render the full text's markdown to plain text before comparing** (`_md_text`, used for the missing check and `shadowed`): `content` is turndown-style markdown, `contentPreview` plain text. Turndown escapes literal `* _ [ ] \` and line-start `- # > 1.`, so unescaped ones are syntax (removed) and escaped ones are restored; `` `code` `` is kept verbatim; `~` is never touched (literal `~~` is indistinguishable from strikethrough). ⛔ Previews and `_merge_text` are not rendered; ⛔ stored / pushed text is never changed.

## Web-pushed messages are not re-pushed when the API recovers: dated identity

- Reason: API `content` is markdown while the web page is rendered text, so blocks often differ; `old_path_seen` only compares block hashes, so a mismatch looked like a new message.
- Identity `<conversation>:dt:<sender lowercase>|<local date>|<clock time>~<fingerprint of all body words>#<index>` (`web_dated_keys` / `api_dated_keys`): the web side dates messages from the header date part (`header_date`:
  empty / Today / Yesterday / weekday / `10/20/2026` / `Nov 7, 2026` / `Nov 7`), the API side converts createDate to local time (tzdata; BC observes permanent UTC-7 from 2026-11).
- Only datable messages count (⛔ an undated sender|clock-time collides with old messages at the same time days earlier): same weekday as today, impossible dates, and
  relative dates in runs starting after local `RELATIVE_DAY_UNTIL_HOUR` (23) (the page may render after midnight) -> not recorded; after the API recovers, fall back to block hashes (prefer re-pushing over swallowing).
- Fingerprint (API body rendered via `_md_text` first; all `\w+` words plus currency / % / ~ symbols; ⛔ not just the start, or another message with the same opening is swallowed) prevents a different same-sender same-minute message / a replacement after recall from being taken as pushed;
  a mismatch only leads to re-pushing. Same fingerprint -> numbered `#n`. Image-only messages have no identity.
- On web pushes it is recorded with `msg_pending`, only for segments whose body blocks are all "pushed now or already seen" (not for unpushed short segments, generic-reminder pushes, over-limit bodies, web baselines).
  API pushes and silent / migration records also record it (not for preview-only messages); the web fallback skips messages recognised as pushed (edited ones are not blocked).
  Messages recognised by the API through it are only recorded; `sent:` goes into `unpushed` (gmail does not treat it as proof of push).
- Web pushed the text but the API shows unpushed attachments (within `CATCHUP_DAYS`): a separate "catch-up of missed attachments" item (not deduped by body hash, does not unblock same-body pushes); nothing pushed if all attachments were already pushed (fingerprints);
  only for dated identities (⛔ also catching up block-hash matches once re-pushed old messages on the first API run).
- Conversations that fell back to the web scrape because the API was not read: list signature not recorded (`reread_sigs`), so the next run reopens it for an API read and identities / attachments are filled in without waiting for a new message;
  if the reopen run still cannot read it, the signature is recorded (⛔ reopening every run would mean api_fail every run and ok_ts never advancing).

## Known gaps

- Turndown edge shapes are unhandled (NBSP list indentation, code blocks / Setext headings / nested prefixes, `]` in link labels).
