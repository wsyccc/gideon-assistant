# Gmail watcher: mail gone at fetch time

## Symptom
If a mail is archived / deleted between UID SEARCH and FETCH, Gmail answers the INBOX UID FETCH with `OK [None]`
(no error). `_fetch_raw` used to return b"", and the blank header was classified and pushed as an "empty mail
(no sender / subject / body)".

## Approach (`services/gmail_watch/imapfetch.py` + `watch.run`)
- `fetch_headers` marks `gone` and also fetches `X-GM-MSGID`. Headers unavailable → record `gone` (watch.log
  `UID n:gone`), advance last_uid, no push.
- Headers available but body not → `fetch_body_any` reads the original from `[Gmail]/All Mail` (readonly) by
  X-GM-MSGID (falling back to Message-ID; substring search results are verified by exact Message-ID), processes it
  normally, then reselects INBOX. Truly not found → record gone + seen, no push. A select / search failure ≠ missing
  mail → do not advance the UID, retry next run.
- Mail that must be retried (backfill failed / model unavailable / partial) has its headers stored in state `refetch`
  (UID → headers); next run merges those UIDs into the SEARCH result. If it was archived meanwhile (header FETCH
  [None]), the stored headers are used to read it from All Mail; cleared only once processed / confirmed gone;
  cleared on UIDVALIDITY change (backfill + Message-ID dedup cover it).
- Fully blank headers (no From / Subject / Date / Message-ID / Received, `headers_blank`) are never pushed, only
  logged; a real mail with Received but no subject / body is processed normally.

## Known gaps
Clearing `refetch` on UIDVALIDITY change; non-MailError imaplib exceptions during backfill. `services/convo_cal`
still treats gone mail as empty (only affects the conversation summary, nothing is pushed).
