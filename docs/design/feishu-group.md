# Elsa group-chat reply rules

Requirement: in a group thread, if Alex @-mentions only Sam (not Elsa), the message is for Sam and Elsa stays out; if nobody is mentioned, or Elsa is among the mentions, Elsa handles it.

## Rules (code: `services/feishu_bot/bot.py::group_ignored`, shared by listener and `_handle`)

| Group message | Elsa |
| --- | --- |
| No @ at all | handles |
| Elsa among the @s (incl. @Sam and @Elsa together) | handles |
| Only others @'d (e.g. only @Sam) | ignores (`ignored-group`) |
| Sent by a bot (`sender_type=app`) | ignores |
| System bot (`bot_id=system`) | not in groups |

One-on-one chats are unaffected. A resale request with a picture sent to the system bot's one-on-one goes to Elsa's resale flow or gets the fixed 「发 Elsa 私聊」 (DM Elsa) reply (talk about someone else selling isn't taken) (`idle-chat-sell-entry.md`). Unregistered speakers in groups are still only logged to `unknown_senders.jsonl`, never answered.
The read-only family member (grandma) is stricter: answered only on @Elsa in a registered group (`family-readonly.md`).

**Course clash card**: in the course-notice group, a quoted text reply to the card (no @Elsa needed) or a button click, by Alex or Sam, settles it, see `course-clash-card.md` (current wiring).

**Pending writes**: in a group, click the card button; typed text needs an @Elsa. An un-@'d "好 / 做" (OK / do) is probably addressed to someone else, so Elsa only hints to press the button or @Elsa (`pending-needs-at`), ⛔ neither executes nor voids it. Topic decision cards are Alex only and aren't posted in groups (`ask-buttons.md`).

## Recognizing "Elsa herself"

- ⛔ Never by display name. The listener carries the mention **id list** into the event as `mention_ids`: SDK events take open_id / union_id / user_id from `mentions[].id`; API replay (`item_to_event`) takes `mentions[].id` (id_type defaults to open_id).
- The bot's own ids: `Feishu.self_ids()` fetches `GET /bot/v3/info` live (the `bot` object is top-level, not under `data`; cached only on success); if unavailable, use the registered `connectors/feishu.py::ELSA_OPEN_ID` (verified to match the @Elsa id in group mentions).
- The listener judges on receipt: ignored messages never enter the 6-second burst (so a message that only @s Sam is not merged with the next one and answered). The callback thread uses only cached ids (`live=False`, ⛔ no network — Feishu requires a reply within 3 seconds); a background thread warms `self_ids()` at startup; after an API failure, no retry for `SELF_IDS_RETRY_S` (600 s), 5 s timeout per call, registered ids used meanwhile.
- If own ids are not cached yet, the callback judges by the registered id: if it is among the @s, batch as usual; a message judged "only others @'d" is ⛔ not dropped outright (the registered id may be stale) — it is flagged `judge_live` and handed alone to the worker thread to judge with live ids (⛔ not batched, otherwise the whole batch would be judged by its last message); meanwhile a background thread re-fetches once (`listener.self_id_refresher`, one at a time), so a wrong registered id self-heals.
- Group burst key = thread + speaker (`listener.burst_key`): since Elsa now answers un-@'d group messages, a stranger and a family member posting in the same thread are ⛔ never merged (otherwise the stranger's text would be processed under the family member's identity of the last message). Timing, voiding and barriers are per thread (one quiet timer per thread); on hand-off the batch is split into consecutive same-speaker runs in arrival order (`burst._runs`), preserving cross-speaker order.
- Confirm / cancel words ("@Elsa 做", "取消", `listener.solo_word`) skip batching: first flush what is already batched under the same key, then process this one immediately. It is a barrier for the whole thread — batches already pending / in flight for every speaker in that thread are finalized and handed off first; later messages cannot void them or reorder behind them; hand-offs enter the pool under the lock so ordering is reliable. Otherwise a follow-up within 6 seconds would be merged into a numbered combined draft that `is_confirm` cannot recognize, and the pending item would not run. Same for one-on-one chats.
- Messages flushed by a barrier are handed off as consecutive same-speaker runs in true arrival order (the latest edit wins). If a confirm-type card is clicked while messages are still batching / processing → reply with the toast "刚收到的消息还在处理,几秒后再点" ("new messages still processing, tap again in a few seconds") and do not claim (`listener.claim_card`, judged per the card's thread so other busy threads do not block; check, claim and job enqueue are atomic under the Burst lock; startup replay also goes through Burst; the kill switch and idle-listing cards are unaffected). Burst timers carry a token so an old callback already waiting on the lock cannot flush new messages early after cancellation. Group messages without @Elsa skip the code fast paths (approve / reject gap proposals, face correction / naming, idle-listing edits; `unaddressed`) and only go through normal conversation; segments already voided by newer messages in the same thread exit before the fast path (`superseded`, they are merged into the new batch and rerun); a merged batch counts as addressed only if every message @s Elsa (`part_mention_ids`; image-only merges are checked per image too, ⛔ not just the last one's @). All photos in a merged batch are kept in order; when text precedes images in a merge, msg_type becomes post (text present → handled as text, ⛔ never rejected as image-only; `burst.merge_events`). Incoming messages and startup replay share one entry point `enqueue`: under the Burst lock, persist a marker first, then batch (replay rebuilds markers and processes items one by one, unbatched).
- Group chats don't carry the source thread (`replyto.from_event` takes one-on-one only): a live deals search asked in a group is still DMed to Alex, ⛔ not replied into the group for the family to see; only one-on-one replies go to the original thread (`reply-to-thread.md`). Batching records the last message's time `last_recv_ts` (`burst.merge_events`).
- Groups don't read institution notices from Alex's mailbox: holiday questions aren't pre-read, and `gmail.course_notices` called by the model / escalation tier is refused too (`course-notices.md`).

Long replies: in groups and DMs alike ⛔ no truncation; the first part replies in the speaker's thread and the rest follow in order in the same thread; with a pending-confirmation echo, the whole echo goes in the last part and the pending item is held only after delivery readback is ok. See `lark-long.md`.

## Prerequisite: Feishu permissions

"Answer without @" requires the app scope `im:message.group_msg` (receive all group messages). Verified via `GET /application/v6/scopes` that Elsa has it (grant_status=1), plus `im:message.group_msg.include_bot:read` (bot messages in the group are also pushed, which is why code excludes `sender_type=app`). If the scope is revoked, un-@'d messages never arrive and the symptom is "no reply without @" — re-enable it in the developer console.
