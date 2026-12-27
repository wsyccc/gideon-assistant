# gmail plugin (source gmail-alex)

- Code `src/gideon/inbox/sources/gmail.py`; reuses gmail-watch's read-only IMAP `services/gmail_watch/imapfetch.py` (readonly select, only UID SEARCH /
  FETCH BODY.PEEK; the app password enters memory only via secret `gmail.app_password`). ⛔ Never touches gmail-watch's own seen state; each reads for itself.
- The source account must equal the mailbox hard-coded in imapfetch (`USER`), else `SourceError` (so this mailbox's mail is never recorded under another source).
- Reads `opts.box` (default `[Gmail]/All Mail`: received and sent, so Alex's replies are included). Watermark `{uidvalidity, last_uid, box}`:
  no watermark / UIDVALIDITY or box changed → backfill with SINCE from `backfill_days` (30) ago; at most `max_per_run` (150) per round, and while unfinished the watermark carries `since`
  so the next round searches the same SINCE (taking only > last_uid); nothing in the backfill window → last_uid = UIDNEXT − 1 (⛔ not 0, the next round would read the whole history). Afterwards `UID last+1:*`.
- Mail deleted / moved (gone) between headers and body is skipped, ⛔ never storing an empty body that takes the dedup key.
- A mail that cannot be parsed (odd headers etc., not an IMAP error) → a placeholder (ext_id `uid:<uidvalidity>:<uid>`, subject 「这封信解析失败」 "failed to parse this mail", ref to the original), ⛔ never blocking later mail.
- One mail: ext_id = `gm:<X-GM-MSGID>` (Gmail's global id; sender Message-IDs can collide, used with uid only as fallback); thread = first References → In-Reply-To → own Message-ID;
  participants = From + To + Cc (lowercase); attachments keep name / type / size; ref = `{imap, box, uidvalidity, uid, message_id, gm_msgid}`.
- Identity: sender_actor = `identity.mail_actor(From)`; mail Alex sends from his address (even with the display name Sam Lee) = alex → direction out.
  When From is this mailbox's owner, the mail must also carry Gmail's `\Sent` label (one more read-only `FETCH X-GM-LABELS` per mail); a forged From gets an empty sender_actor, in.
- Reply: `CAN_REPLY = True`, `REPLY_VIA = ("gmail.send_reply",)` (the capability handles draft confirmation / Sent readback).
- Errors: login refused / network → `SourceError`, this source fails this round, watermark unchanged. Tests: the gmail section of `tests/test_inbox_sources.py` (fake IMAP).
