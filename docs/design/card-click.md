# Cards Alex taps: lifetime, wiring, saying why a tap fails

> Layer above: `feishu-bot.md`. A tap on a conflict-card button said "expired" when really the button wasn't wired; "things
> I have to tap should expire after a day"; on expiry / changed situation say why, ⛔ never a vague "expired".

Elsa first sends the card with "✅ 确认" (confirm) and "❌ 取消" (cancel), then any long supplementary text. The card shows
all pending operations. The exit checks the rewritten answer so it doesn't ask to confirm an operation that isn't pending.
If the reply card can't be attached, say sending the card failed. Manually copied samples keep the original text. Replies
and calendar steps on the same card: `gmail-reply-thread.md`.

## Lifetime

- Confirmation cards (`cardconfirm`) can be tapped for 24 hours (`cardconfirm.CARD_TTL`; "N 小时内可点" (tap within N hours)
  on the card comes from the same source).
- Typing "做" (do it) still only counts for 30 minutes (`bot.PENDING_TTL`: CONFIRM_WORDS include "好 / 可以" (ok / sure),
  and a longer window would take a casual next-day remark as confirmation); a typed turn ⛔ doesn't delete pending items
  between 30 minutes and 24 hours (or the button would die too).
- In that window, typing "取消" (cancel) still voids them (it only does less; the card changes to cancelled, cards_done
  records cancelled); only when aimed at this card: replying to it, or no reply target and no other gap / coordination /
  system plan in the thread awaiting a decision; already tapped ones (in cards_done) are untouched.
- Decision threads (decidegraph: conflict, course-change, gap-plan cards, ownerdecide) don't expire; the thread waits; mail
  calendar confirmation cards use `ttl_days` (7 days).

## Saying why a tap fails

- Confirmation cards: over 24 hours → "卡发出超过 24 小时没点" (not tapped within 24 h); a newer card in the thread →
  "已被更新的一张取代,请点最新那张" (superseded, tap the latest); pending item gone → "超过 24 小时,或已在对话里回过
  「做」/「取消」" (over 24 h, or already confirmed / cancelled in chat); tapped → "已经处理过了" (already handled).
- A card button nobody takes (no bot route, not a confirmation card) → "这个按钮还没接上线,点了没执行(不是过期)" (button
  not wired yet, nothing ran; not expired), log "卡片按钮没人接"; key registered to another app → "要在 Gideon 系统 /
  Elsa 私信里点" (tap it in that app's DM).
- Decision cards where "the situation changed" (business object differs on re-read) get the reason from each flow's recheck
  hook; conflict cards don't re-read the calendar yet.

## Wiring

- `decidegraph.WIRED_BUTTONS` (button key → receiving app) = the bot routes' source of truth;
  `services/feishu_bot/test_cardwire.py` locks both sides; for keys not listed, decision cards send the text without buttons
  and say "按钮还没接上线" (same criterion for sending and for updating on a new round). A new flow is wired in the bot first,
  then added to the table.
- Course decision cards (courseclash / coursechg / courseundo): wiring and thread replies in "Current wiring" of
  `course-clash-card.md`.

## Off-the-shelf evaluation

- Candidates: ① Feishu card expiry / approval flow; ② each flow writes its own expiry and routing; ③ one wiring table in the
  bot + the generic decision node checks it before sending (in repo).
- Maintenance: ③ one criterion, tests lock table and routes; ② again yields "card sent, nobody takes it". ① cards have no
  button expiry setting and approval flows can't take typed replies.
- License / security: ③ repo code, no new dependency; buttons accept only Alex (or the initiator), execution only via the executor.
- Conclusion: build it — routing and decision threads are in the repo; one table + a pre-send check is cheapest.

## Source of truth and periodic checks

Lifetime: `cardconfirm.CARD_TTL` / `bot.PENDING_TTL`; wiring: `decidegraph.WIRED_BUTTONS`. Check the feishu-bot log for
"卡片按钮没人接".

## How changing facts are derived

"N 小时内可点" and the expiry notice are computed from `CARD_TTL`, ⛔ never hard-coded.

## Agent fallback

No model: lifetime, routing and reasons are all code.

## What will change / failure handling

- New decision flow: wire it in the bot before adding to `WIRED_BUTTONS`, else the card has no buttons (tests remind).
- To change lifetime edit only `CARD_TTL`; don't lengthen the typed-reply window with it (confirm words are too broad).
