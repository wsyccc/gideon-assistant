# Deals follow-ups read the context · never resend the same card in a thread

## Failure

In one Elsa thread about a fare, none of the follow-ups was answered:

1. "I already got the difference reimbursed — do I now cancel and book a new one?" → the routing model (`modelturn.choose`)
   picked `clarify` and code answered the fixed "请说明你想继续哪一步…" (please say which step…) (feishu-bot log
   `model-clarify`). turns had `reply=null`: this path recorded no turn.
2. The third returned the same method card verbatim (after the deals gate rejected, it switched to `render`; now `direct_fallback`).
3. The fourth searched the airline + "change" and returned a list of unrelated offers (the fallback used the first valid one).

## What happens now (code criteria)

| Criterion | Where | Does |
| --- | --- | --- |
| Is there anything to "continue" for clarify | `bot.clarifiable` | no pending item / consignment final draft / gap proposal / coordination or system plan / attached image in the thread → `clarify` becomes `dialogue`, the model answers from context or asks itself; kept clarify replies are recorded as doctor turns (`path="clarify"`) |
| Follow-up hint | `repeat.followup_hint` | if Gideon's latest message in the thread cited 〔M/O number〕 → prompt adds "the method card is given only the first time; answer the specific question from the step they have done; for operations the KB doesn't detail, answer by general practice, without numbers" |
| Repeat | `repeat.repeats` | the reply to send is wholly identical to something Gideon sent in this thread **before** this message, or in a ≥3-line body every line except the first appears verbatim there (ignoring leading # / list marks / numbering and bold; inline "-" kept; short lines like "能退。" (refundable) count) = repeat; a different first line is allowed only when it is a heading (#) / a colon-ended preamble without negation / correction wording or numbers (〔M92〕 doesn't count) ("# 不能退款" (no refund), "# 截止 12 月 30 日" (deadline) + the same basis = a correction, not blocked), a correction changing one number / conclusion doesn't count; an explicit "send again / original", or the same question asked again (`same_question`), don't count; messages from other apps or after this one (self already delivered during replay) don't count; if this message isn't in the fetched page = order unknown, don't block |
| What on repeat | answer stage `turnanswer.repeat_gate` | answer once more with `repeat.NUDGE` at xhigh (⛔ not if voided while reading history; ⛔ don't use an unsure / degraded / mail-unread retry; reply-on-behalf path doesn't retry, only blocks at the exit; "what's on today" lists aren't judged); still repeating / busy → `repeat.fallback_text` (say honestly it was sent above and ask which step; ⛔ don't quote them). A degraded reply voided while reading history returns `superseded` (⛔ not marked processed) |
| Exit backstop | `bot.say(fresh=True)` | newly generated answers (chat, cloud fallback, deals code answer) are judged again at the exit; confirmed-execution receipts and investigation conclusions ⛔ aren't (identical receipts for two identical operations are normal); when swapped, doctor turn / chat memory record what was sent |
| Deals fallback when Qwen is down | `bot.deals_down` | a `render` card equal to one sent earlier in the thread → `gate.direct_fallback` (if only titles were listed before and this is the drill-down detail, send it) |
| Which item the fallback picks | `gate.direct_fallback` | named in the question → items explained earlier in the thread and found again this turn (`DIRECT_SHOWN`, only ones Gideon cited; this turn's drill-down first; not when the question names a new merchant) → keyword matches; keyword search with no match ⛔ doesn't substitute the first valid one (lookups by catalog node only, or live search judging the KB sufficient, still give the first) |
| Method-talk date | `manswer.status_problem(dated=)` | citing one method several times in an answer, the first line carrying the talk date is enough; later lines without a date ⛔ aren't forced (ones with another date or relative "yesterday / two days ago / last week" are still checked) |
| "改动:" after rejection | `gate.strip_retry_meta` | rewritten drafts after a deals-gate or missing-link rejection drop lines like "改动:只补了一处…" (changes: only added…) / "sorry, I added a number" before the gates (apologies with content, e.g. "sorry, the official page requires your own signature", stay; lines with a link found nowhere else stay); `RETRY` / `LINK_RETRY` also say ⛔ not to explain what changed |

## How to verify

A replay script under `/tmp`: a fake Lark thread (`thread_messages` returns accumulated messages, `reply_text` only
records), run `bot.handle_event` message by message (real `listener.make_llm`, real runner routing, real `_fresh_executor`
read-only DB); replace `live.default_starter` with a no-op, point `live.state_root` to a temp dir, `MEMORY_FACTORY` returns
None, `DH.turn_done` / `MB.safe_record` record only. ⛔ Don't change `GIDEON_STATE_DIR` (pool credentials live under the state
dir; changing it leaves the runner without accounts).
