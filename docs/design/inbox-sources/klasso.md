# Plugin klasso (source klasso)

- Code `src/gideon/inbox/sources/klasso.py`; reads only the whole conversations klasso-watch drops each round,
  `<state dir>/<opts.spool>/<conversation id>.json` (`convo_cal/klasso`, `services/convo_cal/watch.py::spool_klasso`, not
  rewritten when unchanged). Missing dir → `SourceError` (klasso-watch hasn't run).
- Watermark `{files: {file name: mtime_ns}}`: conversations with unchanged mtime aren't re-read; changed ones are re-read
  whole (the table dedups by msg id). A broken read (being replaced) is skipped this round without a watermark.
- One item: ext_id = Klasso msg id; thread = conversation id; sent_at = createDate (UTC when no zone); ref =
  `{spool, conv, msg}`; the spool carries no attachments, attachments empty. Feed / announcements aren't here but in
  `school_content` (another plugin later if wanted).
- Identity: the sender's person id is matched by `config/actors.toml [[account]] kind = "klasso_person"` (Alex and Sam each
  register their own; ⛔ don't count all family ids as the source owner — what Sam says would be recorded as sent by Alex);
  ⛔ never by display name (someone called Alex may not be ours). Until person ids are registered, our own messages have an
  empty sender_actor / in.
- `MUTABLE = True`: the same msg id in the spool may be a preview first and the full text later (klasso_api preview_only
  never enters the spool), and teachers may edit; changed body / subject updates to the latest (verified by md5 read-back
  after writing); other sources keep the originally received text.
- Replies: `CAN_REPLY = True`, `REPLY_VIA = ("school.klasso_reply",)` (the capability handles Alex's confirmation / read-back).
