# Feishu confirmations: delivery binding and credential-masking shapes

Entry point: "Agent fallback" in `feishu-bot.md`. This page records six release guardrails.

## Confirmations without a reply target only accept versions delivered before receipt

- Failure mode: Alex says "change it to X" and immediately "做" ("do"). Confirm words skip batching and the worker thread is single-threaded, so by the time "做" runs the pending item / plan has been replaced by a new version
  he has not seen, which then gets executed.
- Receipt time `recv_ts` = the earlier of local receipt and Feishu's send time (`create_time`) (`listener.recv_time`; with Feishu delivery delays,
  ⛔ arriving late must not look like having seen the new version). Before batching and when the worker starts, `mark_event` rewrites the same replay marker carrying it; `replay_orphans`
  replays with the marker's original time (old markers without it use the marker time), again taking the earlier of that and Feishu's send time, ⛔ never the replay / start time. `burst.merge_events` takes the earliest in a merged batch.
- Delivery time (same local clock, recorded only after the send returns): pending card / text echo → `shown_ts` in `pending.json`
  (if the output gate replaced the whole echo and the actually sent text `sent_text` lacks it → the pending item is not persisted, reply "没能完整显示,已作废" ("couldn't show it all, voided"));
  coordinator plan read back part by part → `plan_shown_ts` in `coord.json` (`coordbot.reply_delivered(at=)`);
  system plan read back in full → `shown_ts` in `plans.json` (`sysbot.plan_delivered(at=)`).
- Check `bot.seen_before`: for confirm / execute / dispatch without a reply target, `recv_ts` must be later than the delivery time; no delivery time also rejects.
  Model path, degraded path and the legacy no-model path are all checked. On rejection reply "请核对最新确认卡 / 直接回复最新方案" ("check the latest confirm card / reply to the latest plan") and keep the pending item.
  Confirmations that reply to a specific card / plan message are checked against that target, not times. Cancelling a pending item is exempt (no write); cancelling a coordinator plan
  is currently still time-checked.
- Events without `recv_ts` (tests, direct calls) skip this check; all production events go through the listener.

## Speaking in a thread ≠ replying to the card in that thread

- Verified on real messages: typing directly in a thread yields `parent_id` = `root_id` = thread root (also for multiple rounds under a bot root message),
  never pointing at the bot's reply inside the thread. Pending cards, coordinator plans, numbered lists and system plans are all replies within threads, so the old rule
  "parent ≠ card / plan id = replied to something else" always blocked Alex typing "做 / 派吧 / 1 去派吧" ("do / dispatch / dispatch #1") in the thread;
  the legacy path (no model, e.g. Sam and other family) treated any non-empty parent as "replied to this card" and skipped the delivery time, executing unseen new versions.
- Rule `bot.reply_anchor`: `parent_id` equal to the thread root → no reply target (empty); otherwise = a long-press "reply" on a specific message in the thread.
  All four places above plus the final pending execution use it: with a reply target → it must be the current version's card / delivered id; without one → no other coexisting
  kind of pending item / plan in the thread, and delivery time earlier than receipt (`seen_before`). Numbered-list delivery readback records `listed_shown_ts` (`coordbot.reply_delivered`);
  if the thread also has a coordinator plan / pending item / system plan, a target-less "1 去派吧" is ambiguous and is not enqueued from the old list.
- "取消" (cancel) in a thread can therefore reach system-plan cancellation: if the plan has already become a backlog item (`scheduled`), say honestly that it cannot be cancelled, ⛔ never delete the record and reply "已取消" ("cancelled").
- Objects that are themselves the thread root (each selling-preview version is a new root DM, gap proposals, system notifications) are still recognized by `parent / root_id`, unaffected.
- Replays / tests must build events with the real shape (`parent_id = root_id`); only faking "parent = card id" cannot catch this class of bug.

## New coordinator plan / numbered list versions clear old delivery ids

- Whenever `coordbot._remember` writes `plan` (new plan, voided, analysis failed, confirmed), it also clears `plan_reply_mid`,
  `plan_reply_mids`, `plan_shown_ts`; writing `listed` clears `listed_reply_mids`.
- Failure mode: re-drafting only cleared `plan_reply_mid` while `plan_reply_mids` (what confirmation actually checks) remained; after the new version's readback failed, "派吧" replying to the old version still dispatched the new one.

## Degraded publishing ignores quotes and questions

- Degraded `sell.classify` strips quotes and question marks before matching consent words. If the original contains characters from `QUOTE_OR_ASK` (「“发吧”」「可以发布？」「「发吧」」, i.e. quoted "go ahead" / "OK to publish?")
  it only asks a follow-up (`vague`), ⛔ never freezes the draft and hands it to Muse; the model path's publish check uses the same character set.

## Credential-masking shapes

- `scrub_credential_labels` (runner cloud tier, also used when ordinary tasks degrade to Codex / Claude): Chinese labels, English keys (password /
  passphrase / pass phrase / passcode / token / secret …), Cookie headers. Labels may be wrapped in Markdown (`**password**:`,
  `` `password`: ``, `**Password:**`, `**密码：**` (Chinese "password:")); when the value is a separate code block the whole block is masked up to the closing fence, or to the end if unclosed.
  Only labeled values are matched; shapes like long hex strings are only in `scrub_for_cloud` (commit ids in review diffs must survive).
- `scrub_for_cloud` (Feishu routing `modelturn.redact`, every cloud fallback) = the above + Bearer / sk- / long hex.
  `scrub_cn_credentials` masks Chinese labels only, used before compressing Feishu history.
- Fences follow CommonMark: a backtick fence's info string has no backticks, a tilde fence's may; the closing fence is indented at most 3 spaces and uses the same character as the opener
  (```` ```~~~ ```` does not close a backtick block). Lines may carry a quote `> ` / diff `+` prefix (`_LINE_PREFIX`). Inline triple backticks are still masked per line;
  code blocks not following a credential label are not masked (review and investigation need the code). Cookie header labels may carry Markdown too (`**Cookie**:`, `**Cookie:**` followed by a code block).
- English one-time codes (`_OTP_RE`): a code for one-time / verification / sign-in / login / security / 2FA …, or OTP, followed by is / colon / equals
  and a value containing digits is masked; a bare exit / status code is not.

## An action that doesn't fit never ends in a dead-end reply

Failure mode: on an alert thread Alex asks to whitelist it, routing picks an action that can't take the sentence, and `bot.py` answers a fixed "this step could not run…" with no way out.

- The model picks an action not offered in the thread, or the branch can't take it (「修 / 做」 (fix / do) isn't a confirm word, the coordinator branch refuses): `bot.fallback_action` falls back —
  a system thread asking for a plan (`bot.wants_sys_plan` = `is_plan_question` or "add to whitelist") with no plan waiting for 「做」 / queued → `propose`, otherwise → `dialogue`. Writes in dialogue still use the confirm card;
  plans are still reviewed before waiting for 「做」. ⛔ No dead ends: `test_action_fallback.py` scans bot.py and node modules; every such sentence before model-blocked must offer a way out (what to reply to / say).
- On alert threads, 「写到白名单 / 加白 / 以后别报 / 忽略这条」 (whitelist / stop reporting / ignore) (`sysbot.is_whitelist_request`: imperatives only; questions / negations / "did you remember" don't count) goes to `propose` even if the model chose dialogue / diagnose
  (sys_fix / sys_do check their own confirm words first, then fall back to a plan as above; 「修一下 / 别再报错」 (fix it / stop erroring) = fix the root cause, not whitelisting);
  answering and review both carry `sysbot.whitelist_hint` (security: edit `expected_listeners`, external ports into `local_inbound_service_ports`, back up first, then sync the patrol's running copy)
  → after review a 「做」 → `handle_do` files the backlog item; with a plan already waiting / queued (including the model-unavailable degraded path) it isn't forced (⛔ never overwrite plans.json).
- Falling back to dialogue, the prompt says "handling as X failed, nothing ran" (⛔ never "cancelled / confirmed"), and attached images aren't collected into the resale inbox.
- stdout logs `selected actions <name>` per round; reroutes log `action X … falling back to Y`.
