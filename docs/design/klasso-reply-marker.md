# Klasso teacher reply: "outcome unknown" marker

> Split out of step 4 of `klasso-reply.md` (one-page limit). Code: `src/gideon/connectors/klasso_reply.py` `pending_*` / `_newer_teacher`;
> tests: `tests/test_klasso_reply.py`.

## Why

The receipt store only blocks a repeat of the same request_id. If clicking Send ended as unknown and the owner confirms again, that is a new request_id;
the Klasso API may not show the just-sent message yet, so the pre-send duplicate check (`already_sent`) misses it -> Send clicked twice = double send.

## Record and delete

- Before clicking Send, record (conversation, text key, time, teacher's latest message `other_at`, my message ids before sending `before_ids`); if it cannot be written = failed, not sent.
- Delete only this attempt's marker once read-back succeeds (only the one with ts = this sent_at; ⛔ never delete all markers for conversation + text).
- A marker for the same conversation + text within 24h -> failed; ask the owner to check in Klasso whether that message went out. Marker read/write failure = failed.

## When to let through: "a new teacher message = a new reply"

It must be provable that the teacher's message is later than the message sent last time, **comparing Klasso createDate with createDate only**: the previous message already shows in the target conversation
(sent by me, same text, not in `before_ids`, later than `other_at`; take the latest), and the teacher's latest message (later of trigger and target conversation) is later than it.
If that message is not visible yet (not sent / API lag), `other_at` was not recorded, or an old marker lacks `before_ids` = unprovable, still blocked.

- ⛔ Comparing only with the pre-send `other_at`: a teacher message sent after the conversation was read but before Send, or one sent earlier but shown late by the API, is also later than it -> double send.
- ⛔ Converting local clock times. Two variants were rejected in review because they prove nothing: "local Send time + SENT_SLACK" (clock skew bound unverified), and the ss2_gql response `Date` header (the gateway clock and the message createDate clock need not agree; local time is not the true click time either).
- Cost: while the previous message never appears, the same conversation + same text is blocked for 24h; the owner can rephrase or send in Klasso directly.
- Known gap: with identical text it cannot tell which message is this attempt's — an earlier identical message sent before Send but not yet visible may be taken as the previous one (read-back has the same ambiguity).
