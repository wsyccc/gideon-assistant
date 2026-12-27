# Klasso teacher reply: the send record

> Split out of steps 4 and 5 of `klasso-reply.md` (one-page limit). Code: `src/gideon/connectors/klasso_reply.py` `pending_*` / `verify`;
> tests: `tests/test_klasso_reply.py`. State file `<state dir>/klasso_reply/pending.json` (name kept).

## Why

The receipt store only blocks a repeat of the same request_id. If clicking Send ended as unknown and the owner confirms again, that is a new request_id;
the Klasso API may not show the just-sent message yet, so the pre-send duplicate check (`already_sent`) misses it -> Send clicked twice = double send.

## Rule: one Send per conversation + same text within 24h

- Before clicking Send, record (conversation, sha256 of the text key `sha`, time, request_id); if it cannot be written = failed, not sent. ⛔ Never store the plain text: every send stays 24h, and family-school messages
  must not sit in the state directory. Records from before the change hold a plain `key`; the hash is computed on read so they still block, and they are converted at the next write.
- A record for the same conversation + text within 24h → failed, ⛔ never click again; the wording does not distinguish "outcome unknown" from "read-back confirmed" (read-back may match an identical message sent elsewhere,
  ⛔ never say "confirmed sent"): ask Alex to check Klasso first and rephrase to send again. Record read/write failure = failed.
- Read-back (`verify`) ⛔ never deletes or edits records; the read-only check of old messages (`readback`) doesn't either.
- If the same text from me is already visible after the teacher's latest message → the pre-send duplicate check says "already sent" first, no Send (the record is neither consulted nor touched).
- No migration: there were no old-version records at rollout.
- Cost: if the teacher sends something new and Alex wants to reply with exactly the same words (even after a confirmed read-back), within 24h they must rephrase or send in Klasso themselves.

## Why "a new teacher message" doesn't let it through, and confirmed read-back doesn't delete

The earlier version let it through when the previous message was visible (mine, same text, not in `before_ids`, later than `other_at`) and the teacher's latest message was later than it, and deleted the record on confirmed read-back.
With identical text it can't tell which message the last Send click produced: an identical O sent elsewhere (phone) before the click and not yet shown by the API also meets those conditions, and read-back accepts it too (no earlier than
`SENT_SLACK` seconds before the click). A teacher message M after O but before the click lets the record through (or read-back takes O and deletes the record, and M shows a little later), while the earlier send actually went out after M
and just isn't shown yet: confirming the same text again, the duplicate check only looks after M = double send.
What can be read from the conversation can't separate the two: both look like "old teacher message → same text → new teacher message" (with API lag "not shown" is not "not sent",
and the createDate values read give no lower bound of "after the Send click"). ⛔ No converting from local / gateway clocks (not sound).
Read-back still accepts "my latest message not present before sending = the text, no earlier than `SENT_SLACK` seconds before the click": matching O only affects whether this attempt reports success or unknown, it no longer deletes the record.

Letting "a new teacher message" through again needs identifying the very message the Send click produced (the message id in the send response; no real send yet, its shape is unseen).
