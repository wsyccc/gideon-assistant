# Splitting long Feishu messages into threaded continuations

> Requirement (general): any Elsa / system-bot push or reply longer than one message is ⛔ never truncated;
> the first message carries the conclusion + head, the rest continue in order **in a thread under that same message** (reply_in_thread), labeled like "续 1/3" (cont. 1/3); every part is read back; retries never duplicate.

## The triggering case

A "cut off" card turned out (via `raw_card_content` readback) to be stored in full by Feishu; the trimming was the deals service's own excerpting (`EXCERPT_MAX`), fixed separately.
This work is the general half: remove **every** truncation point in the send path and turn over-long content into threaded continuations.

## Former truncation points (all changed)

| Location | Before | Now |
| --- | --- | --- |
| `feishu_bot/bot.py::fit_reply` | reply + pending echo over 4000 chars: cut the model text and add "…(已截断)" (truncated) | no cut; when over, insert `lark_long.BREAK` before the echo so the whole echo lands in a later part |
| `lark_render.render` plain-text degrade | `strip_md(text)[:4000]` | no cut (each part is already ≤ 4000) |
| `connectors/feishu.py::post_content` | each text segment `[:4000]` | no cut (long push bodies are split first) |
| `lark_cards._evidence` / `dispatch_card` | evidence cut at 1200 chars, dispatch body at 1800 | no cut; titles over 60 chars move whole into the first body line |
| `cardconfirm.pending_card` | description in the confirm card cut at 300 chars | kept as is; over `SUMMARY_MAX` (1500) the bot first sends the full text, and the card says the previous message has it all |

## How to split (`src/gideon/lark_long.py`)

- Per-message capacity `PART_CHARS = 4000` (the old `feishu.MAX_TEXT`, which used to truncate). Each part body ≤ `PART_BODY`
  (60 chars reserved for labels); a 4000-char part rendered as card JSON is far below 30KB, so every tier of the degrade chain (card → post → text) holds a full part.
- Split-point priority: paragraph (blank line) > line > bullet separator "  •" > sentence end > clause > space > hard cut; `[text](link)` is never split; tables split by row with the header repeated per part;
  split code blocks get their fences completed per part. If a very long details line follows the conclusion, a chunk of it fills the first part (⛔ a first part with only the one-line conclusion).
- Labels: the first part gets "〔没发完:后面还有 m 段,接着发在这条消息的话题里〕" ("not finished: m more parts in this thread"; placed before any "细节:" collapsible, ⛔ never hidden inside a collapsed-by-default panel);
  part k starts with "〔续 k/m〕" (cont. k/m). Push-card variant: a grey line before the first card's footer (`lark_cards.mark_more`); continuation cards get "〔续 k/m〕" before the title and no footer (`mark_part`).

## How to send (`connectors/feishu.py`)

- Thread replies / DMs / groups (`reply_text` / `send_text`) all go through `_rendered`: if it fits, one message as before; otherwise the first part goes via the original exit and the rest via `thread_parts`
  in the first part's thread (if the first part is itself a reply in someone's thread, continuations go into that same thread), 0.3 s apart (Feishu rate limit 5 msgs/s).
- Pushes (`notifyfeishu.deliver`): if header (source expert / category / service / evidence) + captions + body do not fit, split by body (evidence over 1200 chars is merged into the end of the body and split with it);
  the first message (category card / text / image post; images only in the first) goes via the original route, and continuations follow **under each recipient's message** (DM, group thread and dedicated group alike); continuation cards use the generic layout
  (category layouts re-parse "label: content" and would drop a carried-over half-segment such as a dispatch-evidence tail), titled "〔续 k/m〕", falling back to text on explicit rejection.
- With evidence merged into the body, when the first card's dispatch layout has 「卡在 / 要你做」 (stuck on / you need to do), the rest of the body stays as is and all lines after 「证据」 (Evidence) go into the evidence panel (every line starting with 「证据」 counts; `lark_cards._dispatch_rest`).
- Per-part uuid = `key:partN` (push continuations use `key:body:partN`, ⛔ colliding with the connector's inner split uuids); ledger
  `<state dir>/feishu/long_parts/<key+content hash>.json` records per part: pending / sent message_id / formats rejected / formats with unknown outcome;
  a file lock is held from claiming a part until its result is recorded (⛔ two processes sending the same part):
  - retries of the same message (bot reply raised mid-way, Feishu redelivery) skip sent parts; a continuation with an unknown result (network error / no message_id) is retried in place twice with the original uuid;
  - a part with a previous unknown result is resent with the original uuid within 50 minutes (Feishu dedups same uuid for 1 hour); past the window ⛔ no resend, raise unknown;
  - explicit rejection (`api`) = not sent: clear pending only if there was no earlier unknown attempt; record the rejected format so retries skip it (⛔ going back to a rejected format with a new uuid);
    if a format had an unknown outcome and is now rejected, ⛔ never degrade to another format (the earlier attempt may have been delivered). Ledger kept 7 days.
- Readback: after all parts are sent, `GET` each by id once; a continuation is ok only if its parent_id / root_id is the first message or it shares the first message's thread_id; push delivery records
  `parts` / `parts_readback`, and `verify_push` treats a missing part or any non-ok part as unconfirmed (unknown, ⛔ no rerun). A network drop mid-continuation = `NotifyUnknown`,
  with the delivered list including the parts already sent.

## Pending-confirmation echo (bot)

A text-echo pending item is persisted only after the echo (the last part of a long reply) is delivered and every part reads back ok; unsendable / incomplete readback → voided with an explicit "这次要做的操作已经作废" ("this action is voided"),
⛔ never letting Alex reply "做" after seeing only the first parts. Confirm-card path: an over-long description is first sent in full as text; if readback is incomplete the card says "可能不全;要做的操作都完整列在这里" ("may be incomplete; the full action is listed here").
Ordinary long replies with incomplete readback are only logged to stderr (every part got a message_id), ⛔ never resent.

## Existing options

- Candidates: official reply_in_thread, CardKit streaming cards (still capped at 30KB), a cloud doc link (new permissions, extra tap), third-party splitters (inactive, plain-text only).
- Security: existing app and `im:message` permission only; the ledger stores message_ids and times, never bodies.
- Decision: write it ourselves (~250 lines), since splitting must tie into lark_render parsing, the degrade chain, uuid dedup and executor readback.

## Source of truth and periodic checks

Source of truth = this page + `lark_long.py` (split / labels / ledger) + `Feishu.thread_parts` (send / readback). If Feishu changes its uuid dedup window, rate limits or message limit,
update the constants and `tests/test_lark_long.py`.

## Deriving changing facts

Capacity, label room, dedup-window margin and ledger retention are code constants (`PART_CHARS`, `LABEL_ROOM`, `UUID_SAFE_S`, `KEEP_S`);
the echo limit `bot.MAX_ECHO` and card description limit `cardconfirm.SUMMARY_MAX` must be ≤ `PART_BODY` (locked by `test_long_reply.py`).

## Agent fallback

Pure code, no model calls: over-long model output is split and continued, ⛔ never asking it to "write shorter".

## What may change / failure handling

- Continuations live in the thread (main chat shows the first message + "N replies"); `PART_CHARS` can be raised within the 30KB card limit.
- A part fails to send: bot reply raises → Feishu redelivery / startup replay continues from the ledger; pushes record unknown, ⛔ no rerun (recipients may already have the first parts).
- The result card after a card-button confirmation (`cardconfirm.result_card`) still truncates details at 1500 chars; tracked separately.
