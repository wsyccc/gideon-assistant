# Unified family-message entry (continued): klasso-watch pushes go through the entry graph

> Main page `msg-entry.md` (handled ledger, entry graph, the Gmail path). This page = part two: klasso-watch's own pushes also enter the entry graph
> and are combined with the chat-calendar's Klasso conversation into one. Code `services/klasso_watch/watch.py::entry_push`, `services/convo_cal/watch.py::klasso_branch`.

## Why

A teacher's lesson change in a Klasso conversation used to produce two pushes: klasso-watch's summary, and convo-cal's "schedule changed" after updating the calendar from the same conversation (spooled by klasso-watch).

## How it works

1. **Every push unit goes through the entry graph** (`entry_push` → `msgentry.flow.run`, source `klasso-watch`): one message per update / notification / conversation item.
   Keys (`entry_keys`): conversation messages read from the API = `klasso.conv:<conversation>` + one `klasso.msg:<message id>` per new message; others (updates, notifications,
   web-fallback conversations, resent attachments) = `klasso.item:<this watcher's push key>`; only a single conversation with a branch carries `klasso.conv` (on resent attachments / merged empty-message units it
   would merge several conversations into one and take over branch results stored after someone else's failed push). Success records `convo-said` / `pushed`; pushed but crashed before writing `seen.json` → next round the entry graph says dup, ⛔ no second push.
   dup is judged only on stable identity (`entry_stable`: API message id / API update `item:<id>`); web-fallback notification / update keys carry relative days and sequence numbers,
   so they go `always` (⛔ the 60-day ledger must not swallow new content whose key collides days later). Push failed → the combined message stays in the ledger and is resent unchanged next round.
2. **New conversation messages carry the chat-calendar branch** (`branch_conv`: a single item with message ids, not a resent attachment): `klasso_branch(conversation id)` locks
   convo-cal state (the same `watch.lock` as the timer) → reads the spool just written (same `klasso_thread` as the timer, same signature) → judges / writes the calendar
   (executor + request_id + read-back as usual, own_cal records `by=klasso-entry`) → records the signature, moves the result into `handed` then the ledger (graph `convo-thread`,
   `convo-cal-flow.md`; shared with Gmail's `mail_branch`). Combining: summary first; in 「要做」 (to do) schedule entries for these days and "can add to calendar" sentences only about these days are removed
   (`drop_handled`; criteria `msgentry.flow.drop_todo_days` / `all_days_handled`, shared with Gmail), then the calendar part, and the title gets 「· 已改日历」 (calendar updated).
3. **Not judged / unexpected** (lock not obtained in 30s = the timer is running, spool unreadable, config unreadable / code errors that would recur every round) → the branch returns `{}`: the summary is pushed at once (⛔ never hold urgent news such as a same-day cancellation),
   ledger `pushed`, signature not recorded, the timer judges and reports separately. **Judged but not finished** (model or calendar failed) → this item isn't pushed or marked read, retried whole next round;
   after `CONVO_TRIES` consecutive times with the same request_id stop waiting and push the summary. The count is in `convo_tries` in `seen.json`.
4. **The convo-cal timer waits for klasso-watch first** (`wait_for_klasso`): a non-own message in a Klasso conversation with no ledger status yet and sent less than
   `KLASSO_WAIT_MIN` ago → don't judge that exchange this round. klasso-watch stopped / didn't push it (snippet covered by the Gmail fallback, same text pushed from another conversation…)
   → after the wait, judge and push separately; conversation messages this watcher handled without pushing through the entry graph (first-run bookkeeping, old criteria, covered by the fallback, same text pushed elsewhere…) are recorded
   `seen` at round end (`mark_quiet`), so the timer doesn't wait for nothing. What the timer has reported is booked with each `klasso.msg:<id>` of the conversation: klasso-watch later treats the summary as elsewhere
   (no branch, a note that the calendar was reported separately, 「要做」 for those days removed).

## Duplicate-handling check

1. Who reads Klasso conversations: klasso-watch (summary push), convo-cal (spool, calendar), gmail-watch (Klasso notification-mail fallback).
2. All three reconcile against the ledger: klasso-watch ↔ convo-cal via `klasso.msg:<id>` + waiting; klasso-watch ↔ Gmail fallback via body snippet (main page).
   Gmail fallback records carry the mail time `mt`; klasso-watch checks each message's createDate, and more than `MSG_NEAR_S` (6 hours) apart is not the same one
   (a teacher resending the same sentence in the same conversation next day ⛔ must not be cancelled by the previous day's fallback; unknown message time uses the old 36-hour rule; records from before without `mt` only cover messages sent before the record;
   unparsable mail Date records no `mt`).
3. Replay tests `services/klasso_watch/test_entry.py`: lesson change = calendar + one summary (control without branch = two), timer waits then falls back,
   timer spoke first → summary treated as elsewhere, busy lock still pushes, unpushed marked seen, unfinished branch retried then pushed, crash after push doesn't repush, failed push resent unchanged, dry-run writes nothing.

## Existing-solution review

- Alternatives: convo-cal state checks in klasso-watch (a patch, both still push); a message bus (resident service). Conclusion: reuse the accepted entry graph and ledger — no new dependency or service, no open port, ledger 0600.

## Source of truth and periodic review

Truth stays the Klasso conversations / iCloud calendar; a lost ledger falls back to each side's dedupe (more pushes, none missed). `service-health` watches both.

## How changing facts are derived

Wait time and retry count are code constants (`convo_cal.watch.KLASSO_WAIT_MIN`, `klasso_watch.watch.CONVO_TRIES`); send time is Klasso createDate in local time (`_klasso_when`).

## Agent fallback

The entry graph calls no model; judging in the branch still goes through runner (reasoning tier), all failed = branch unfinished (see 3); a failed summary still means no push and not marked read.

## Future changes / failure handling

- The rest of `klasso_watch.run` is now a graph (`klasso-watch-flow.md`); EXS pushes go through the entry graph too (`exs-watch-flow.md`):
  before pushing, klasso-watch also checks full same-text announcements EXS already pushed (`exs_covered`, dedup node log 「EXS 群已推过同文的学校公告」).
- Timer waiting too long: look for 「等它那一轮」 (waiting for its round) in the convo-cal log; if klasso-watch keeps not pushing it, the wait is at most `KLASSO_WAIT_MIN`.
- To replay one: delete its `klasso.msg:` keys from the ledger, then remove `api:<message id>` from `msg_seen` in klasso-watch `seen.json`.

## Klasso notification mail (where duplicates leaked)

Some "fallback pushes" repeated messages klasso-watch had already pushed. The leaks:
1. **The 60-minute grace wasn't enough**: klasso-watch pushed later than that, Gmail's fallback went first, then it pushed anyway.
2. **Evidence required a complete round**: `klasso_evidence` needs a round after the mail covering ok_ts / conv_ok; another conversation failing to read stalls ok_ts → "can't reconcile; watcher recorded it" pushed anyway.
3. **Update item.x was never accepted**, so it was always pushed after the grace (fixed: matched by klasso-watch's recorded push key, `gmail-watch-flow.md`).

Fix: both sides reconcile by body (above): Gmail checks on direct push and after the grace; klasso-watch checks before pushing. The old time-window criterion stays (fallback when the body can't be matched).
