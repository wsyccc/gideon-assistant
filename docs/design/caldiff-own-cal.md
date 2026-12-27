# Calendar confirmation card: noted in the summary + confirmed writes recorded in own_cal

> Continuation: main graph and card threads in `gmail-caldiff-flow.md`, entry graph and processing record in `msg-entry.md`.
> Code: `caldiff_cards.record_own` / `own_rows`, `caldiff_flow.Deps.own` / `own_real`, `watch._run_caldiff`,
> `msgentry.flow.card_note` / `with_card`.

## Why

A teacher's mail = one summary (composed by the entry graph) + a confirmation card when there are changes the conversation
calendar didn't cover (Elsa DM to Alex). The summary didn't mention the card, so the family saw two items without knowing
they were one thing; and calendar writes from tapping "确认" (confirm) weren't in the shared processing record, so later
calendar diffs from other mail treated the missing / extra lesson that day as an external change and asked again.

## The summary mentions the card

- The gmail-caldiff graph `process` returns (status, proposals); gmail-watch `_run_caldiff` hands back `{card, prop}` (old
  fakes returning only status still work); the entry graph's caldiff node takes it (`card`), and after composing,
  `with_card` appends a sentence:
  - sent + proposals: "📌 日程确认卡:N 项家庭日历改动待你确认、N 个日程疑问,已由 Elsa 单独私信 Alex(在卡上点「确认写入日历」…)"
    (confirmation card: N calendar changes to confirm and N questions, DM'd to Alex by Elsa; tap "confirm write to calendar");
  - unknown: "已尝试私信 Alex,发送结果不明,请看一下 Elsa 私信" (tried to DM Alex, result unknown, check the Elsa DM);
  - skip / retry / dry_run / sent before (no proposals) → nothing. No summary (nothing to say) → the card is the one item.
- A failed push is re-pushed as is next round (the composed item is booked first), card sentence included.
- "Attach to the same message" isn't possible: summaries go to the course / EXS group by routing, the card only to Alex's
  DM → so it is noted.

## Confirmed writes recorded in own_cal

- After the card thread's execute (inside the feishu-bot callback) has written each item, `record_own` records every
  succeeded one in the processing record own_cal: by=caldiff, deduped by request_id (crash-recovery replays don't record
  twice); cancel / time change day = the originally scheduled occurrence, a time change also records `new_day`; adds record
  the new day, all-day without times. Unknown / failed / blocked by the pre-write check are not recorded. Waits for the lock
  at most `OWN_LOCK_S`; a recording failure only logs, ⛔ doesn't change the result card.
- "Family calendar changes Gideon itself made recently" in the calendar-diff prompt = known.own from the entry graph ∪ a
  read-only snapshot of the processing record (`own_real`, deduped by request_id): non-teacher mail / reruns (known may be a
  previous round's snapshot) also recognise our changes. Time changes list both days; expiry goes by the later one.
- The processing record is a local file on server: shared only because feishu-bot, gmail-watch and convo-cal run on the same
  host and user; feishu-bot's code-reload dependencies include `caldiff_cards.py`.

## Not done (queued)

- Cards run after the summary was pushed (non-teacher mail), or sent only on a retry: the summary isn't amended.
- The course-change subgraph's own writes aren't in own_cal and its card isn't mentioned in summaries; the conversation
  calendar plan doesn't read own_cal (gideon-calendar).
- Low-severity review items: own_rows outside try, no backfill after unknown is reconciled, no hint for an unknown card when
  there is no summary.

## Off-the-shelf evaluation

- Candidates: ① add two hand-offs in the existing entry graph / decision thread (this page); ② a new "message merge" service
  turning summary and card into one card; ③ a Feishu thread reply hanging the card under the summary.
- Maintenance: ① two pure functions and one Deps field; ② changes recipients and button permissions of two paths;
  ③ summary and card aren't in the same chat, impossible.
- License / security: ① no new dependency, the record stays 0600 on the host.
- Conclusion: build ① — on the entry graph and decidegraph threads; ②③ are too big or impossible.

## Source of truth and periodic checks

Calendar = iCloud family calendar; write results = executor receipts; own_cal is only a "we changed this" hint, losing it
costs at most one extra question. See by=caldiff rows in `msgentry/ledger.json`.

## How changing facts are derived

"Not yet past" is computed from local today (the later of the original and new day); counts on the card (changes /
questions) are counted from this round's proposals, ⛔ not stored.

## Agent fallback

No model; the model is only in gmail-caldiff's extract (see the main page).

## What will change / failure handling

- Log "caldiff 写成的日历记 own_cal 失败" (failed to record own_cal for a caldiff write): calendar and result card are
  unaffected; that day may be asked about once more.
- If the processing record moves to another host / to NAS PG, change `record_own` and `own_real` together.
