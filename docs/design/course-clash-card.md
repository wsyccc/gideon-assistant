# New-course conflict decision card course-clash

> Layer above: `course-conflict.md` (check subgraph, who goes through it). Thread `course-clash:<id>` (decidegraph, NAS PG).


The card lists both sides and dates (grouped by old series, beyond 8 "…共 N 次" (N times in all)), with three buttons
(`CHOICES`, the only copy of the labels):

- **Add the new course, stop the old one from the first conflicting day (resume date TBD)** (if that day has passed when
  tapped → from today, ⛔ never cut the series back into the past): school-day blocks → executor `calendar.school_day_pause`
  (pauses the whole block, reconciles after writing the override file; the daily reconcile ⛔ doesn't restore it); other
  series → cancel only the conflicting occurrences in the range (`cancel_occurrence`; more than `STOP_MAX` → nothing done,
  back to pending so it can be clarified).
- **Keep both**: change nothing, the source writes the new course.
- **Don't add this course**: the source writes nothing (MyCity pushes once "you decided not to add it").

**Reply in words** ("this Friday 12-18 is the last After school day, resume date TBD"): `reply(ask, text)` uses the runner
only to turn speech into choice + first stop day + resume date (call site `course-clash-reply`); code gate `check_reply`
verifies (option in the table, dates from 60 days before today to 400 days after, resume later than start; only a resume
date given → keep it, first stop day defaults to the first conflict day, `stop_range` fills in and re-checks; "X is the last
day" → first stop day = the next day, stated in the prompt; a first stop day before today is refused — with resume TBD the
series would be cut the day before, erasing lessons already held). Only then is the pending interrupt resumed (same thread
lock as the buttons, interrupt consumed: one reply and one tap, only the first counts). The range is carried into thread
state `range` (`ClashDecide.wait`, the only extra).
Execution request_id = `course-clash:<id>:pause:<block>:<from>:<resume|open>` / `…:x:<uid>:<occurrence>`; write plans
brought along use their original request_id (n-th tap adds `:n`).

**Group sending**: `WIRED_BUTTONS["courseclash"] = "any"`; new threads take the "Mia课程通知" (Mia course notices) group
from `gmail.course` in `notify.toml`, sent by Elsa with `chat_id`. Idempotency key `course-clash:<id>`, target group read
back by message id; unclear read-back keeps the message id and thread, and the source neither reports delivered nor
resends. The checkpoint records `delivery_bot`; CLI card close updates via the original sending app. Existing threads keep
being decided on their original card.

**Current wiring** (`services/feishu_bot/clashwire.py`; tests `test_cardwire.py` system DM, `test_clashgroup.py` course group):

| Where | Who counts | Condition | Executing identity |
| --- | --- | --- | --- |
| "Mia课程通知" group (Elsa) | Alex / Sam | chat id = registered `gmail.course` chat_id, thread `delivery_bot` = elsa | whoever tapped / spoke (Elsa open_id) |
| System bot DM (old cards) | Alex only | thread `delivery_bot` = system or missing | Alex union_id |

- Identity comes only from the Feishu-authenticated speaker / tapper, never self-claims in text; outside the group,
  unregistered, not allowed to give orders, another app → not executed (buttons answer why). `coursechg` / `courseundo`
  (`cards.handle_action`) remain system-DM, Alex only.
- Buttons: value carries `courseclash` → `conflict.handle_action` (`delivery` not matching the thread, or card message id
  mismatch → not executed). Not tied to a thread, bypasses the listener's thread barrier; callback chat id from
  `context.open_chat_id`.
- Thread replies: before the model, find the id by this app's `message_id` → `conflict.reply`, result goes back into the
  same thread. System DM matches the thread root. In the group only a reply targeting this card counts (quoting it, or
  typing in its thread; quoting another message doesn't), questions (ending ? / 吗 / 么 / 呢) don't count, and every merged
  burst message must reply to the card. No @Elsa needed (messages that @ only others follow group rules, `feishu-group.md`).
  Not a clash-card thread / wrong person / other group / decision DB unreadable / model can't tell which choice (asking
  why it clashes, still discussing) → normal chat; parsing happens outside the DB connection, and a new message in the
  thread during parsing voids this one (⛔ not applied); messages arriving after application don't lose the result. An error
  after application → "result unknown, don't tap again yet" (⛔ never say not executed). Thread roots checked and found not
  to be clash cards are cached in process (≤500), not while a just-sent card hasn't recorded its message id. Replies in a
  finished card's thread also go to chat (⛔ not executed again).
- Two people one after another / at once, or typing after tapping: thread lock + the same interrupt, only the first runs.
  While the previous one hasn't finished (or the process died), only the decider (thread `by`) tapping the same option can
  resume; others or other options don't execute.
- Unwired keys: the generic decision node checks `decidegraph.WIRED_BUTTONS` before sending; for keys not listed it sends
  the text, removes buttons and says "按钮还没接上线" (buttons not wired yet) — ⛔ never a card whose tap does nothing.
CLI `bin/gideon-python services/course_change/conflict.py reply --ask cx-… --text '…'` (server) still applies manually.

**Card face**: "来源" (source) is required (`conflict.gate` returns unreadable without it, ⛔ no card with an empty
"来源:"); the reply example is composed from the two sides of this card (`reply_example`: old arrangement and day of the
earliest conflict, e.g. "Mia 补课(Jamie 老师) 从 12-20 起停,恢复日待定" = stop from 12-20, resume TBD), ⛔ never hard-coded.

**Closing a card**: when the matter was settled elsewhere (e.g. the mail exchange shows it was a time change and the
calendar is fixed) → `conflict.py close --ask cx-… --why '…'` (server): resumes the wait, recheck sees `closed` → no option
runs (status=skipped), the card says "这次没执行:已收掉:<reason>" (not executed, closed); when the source checks the new
course again → skip, ⛔ no new card. Processed / unknown cards can't be closed (rc 1).
The feishu-bot process loads `services/course_change` (included in its code-reload dependencies in `config/services.toml`:
editing it restarts the bot on autosync).


## Off-the-shelf evaluation

- Candidates: ① own button state machine + file proposal store (old caldiff, migrated away); ② Feishu approval flow; ③ the
  repo's generic decision node `decidegraph` (PG threads, Alex only, only the first tap, crash resume).
- Maintenance: ③ same as caldiff / course-change cards, `ClashDecide` only adds "resume value carries a date range"; ② needs
  an approval template and can't take a sentence reply.
- License / security: ③ in repo + LangGraph MIT; writes only via the executor (request_id + read-back).
- Conclusion: use as-is — the generic node already has claiming / resume / Alex-only; the clash card only adds a date range.

## Source of truth and periodic checks

Decision progress = NAS PG thread `course-clash:<id>`; interrupted threads piling up in `bin/gideon-dev graph status` =
nobody tapped. Two weeks after completion the thread is pruned and the choice is no longer readable (`peek_card` →
pruned); MyCity records its own `clash_skip` / `clash_ok`.

## How changing facts are derived

Default first stop day = first conflict day (today if passed at tap time, `stop_range`); reply dates are turned into
YYYY-MM-DD by the model and code checks the range from today, stop not before today, resume after stop; ⛔ no hard-coded dates.

## Agent fallback

Only the `reply` parsing step (runner call site `course-clash-reply`); all failing / invalid → not executed, answer "didn't
understand", buttons still work.

## What will change / failure handling

- Wrong choice: for a pause use `calendar.school_day_pause clear=true` or give resume; re-add cancelled occurrences by hand.
- Buttons / thread replies wired but no reaction: check the feishu-bot log for "冲突卡话题查单号失败" (clash thread lookup
  failed) / "卡片按钮没人接" (nobody handled the card button). Open item: business objects are not re-read before execution.
