# Klasso notifications are pointers

> Parent doc: `klasso-watch.md`. Problem solved: a "post was updated" notification used to produce an empty card ("project updated, 0 images") right after the post itself was pushed, and the model mislabelled the source as EXS.

Notifications such as "X commented on <child>’s post: "quoted text"" or "<child>’s item was updated." carry no content themselves. `notif_target` resolves the post they point to
(with a title: match by title; without: the post being pushed this run, or the single post that changed against the snapshot). If the target is being pushed this run as a new post / was already pushed and unchanged / cannot be resolved /
has several candidates -> **not pushed, logged** (`notification "…" not pushed: <reason>`). ⛔ Never push an empty "updated" card. Only additions are pushed: a comment notification only takes that commenter's new lines;
"updated" pushes only new lines + new images. Baseline `feed_snap` (post key -> hashes of body lines already told to the owner + image asset ids): backfilled for old posts on first run / migration,
recorded after a new post is pushed, refreshed for the target post after a notification push. The source is whatever the service is: the prompt forbids naming another source, and `fix_source` in `render` rewrites "EXS parent portal" back to Klasso.

Example log lines: `notification "<child>’s item was updated." not pushed: target post not found…`,
`notification "<teacher> commented on … "Literacy Rotation" not pushed: target post <time> already pushed with nothing new`.

## Comment notifications: original comment text + post photos; say so when unreadable

Case: a post was pushed before it had comments; the teacher later added the first comment. Old code took the quoted text as the post title and dropped the images.

- Klasso posts have no title field; the teacher's description = her first comment. The quoted text is used only to find the post, ⛔ never as the comment content; the comment = the commenter's new lines in the target post.
- `comment_item` gives the model material split by code into "post description" and "X's original comment: “…” / not read ⛔ do not guess"; `comment_card` lays out three sections in code; the original-comment / not-read line bypasses the model and is passed verbatim by the output gate.
- `ctx_images` = the target post's photos, re-attached even if pushed before (bypassing the push ledger; fingerprints not recorded; deduped within the batch); if not downloaded, the push refers to the earlier one.
- Not readable: `notif_wait` first waits `NOTIF_WAIT` (30 minutes); if still missing, push "not read" honestly. While waiting the round counts as unfinished (`ok_ts` does not advance). After a comment push the snapshot only absorbs the pushed commenter's lines (other people's comments whose notifications have not arrived stay pending); commenters are matched as a whole word "name + colon / whitespace".
  If one of the commenter's lines starts with the quoted text (the description was pushed with the post) -> not pushed. Known trade-off: if the teacher's second comment has not synced and the quote is her description, it is also skipped.
- "Updated" (no commenter): unchanged — not resolvable means not pushed.

## Existing-solution review

Candidates: Klasso's own notification emails / push (not enabled on the account, and only a one-line hint without body); Klasso has no public API.
Maintenance: no new dependency, maintained in this repo with `watch.py`; licence / security: no new surface.
Decision: build it — a pure function added to the existing fetch; nothing off the shelf maps a notification to its post.

## Source of truth and cadence

Source of truth = the feed body + FEED_IMG_JS image URLs fetched in the same run (not the notification text); one run every 15 minutes (klasso-watch in `config/services.toml`).

## Deriving facts that change

Notification text truncates titles (`...`) and uses ’ “ ” quotes: match by normalised substring. "Added" = current body lines / image asset ids minus `feed_snap`, independent of time.

## Agent fallback

Whether a notification resolves is decided entirely by code, never by the model. Only resolved items go to summarisation (standard chain); whole chain unavailable -> no raw text, retry next run.

## What may change / what to do when it breaks

- Klasso changes notification wording (no longer "commented" / "was updated"): only leads to "unresolved -> not pushed", visible in logs; grep watch.log for `notification "…" not pushed`.
- Target post is behind "Show More" (very old): unresolved, not pushed — intentional.
- Suspected missed comment: check `feed_snap[<post key>]` in `seen.json` and the reason in that run's log.

## Conversation pushes record a reply pin

Conversation pushes (`run(pin_reply=True)`) pass `{conv_id, teacher, teacher_id}` via the `klasso` argument of `notify.owner_push` into notify_ctx (`reply_target`: recorded only when the whole unit has one real `conv.…` id; teacher = sender of the last new message). "Reply to the teacher for me" in that thread pins the conversation from it; see `docs/design/klasso-reply.md`. Feed / notification pushes record nothing.

## Reconciliation with Gmail notification mails

Messages pushed with full content (per-message text read from the API; preview-only reads are neither recorded nor
compared) are recorded whole in the shared family-message processing record (ref = conversation id), and Gmail recognizes
their notification mails by the conversation the mail links to. Before pushing, check whether Gmail has already pushed the
same message of that conversation from a notification mail as a fallback within the last 36 hours (every message covered;
ones with images don't count) -> don't push, record unpushed. Gaps and criteria: `docs/design/msg-entry.md`.
