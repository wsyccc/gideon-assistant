# Activities that follow school: attached to EXS school days

Some activities (e.g. a weekly Nature Walk) only happen when EXS is in session; that relation should be written when the
activity is created, so updating EXS school days also knows about it. Root cause: `calendar.create_recurring` +
`holiday_shift` built an independent weekly series, holidays computed once, no UNTIL; school-calendar-watch only maintains
the blocks in `config/school_day.toml` and didn't know it.

## Where the relation is written (`src/gideon/connectors/school_follow.py`)

- The series master VEVENT carries `X-GIDEON-FOLLOWS:exs` (which school-day blocks it follows; `config/school_day.toml`
  `[follow] exs = ["exs-mth", "exs-fri"]`).
- Days removed because EXS has no school: written as EXDATE and recorded in `X-GIDEON-FOLLOW-SKIP:<YYYYMMDD,…>`.
  **An EXDATE not in SKIP = a single cancellation** (teacher says not that week → `calendar.cancel_occurrence`); reconcile
  ⛔ never restores it; if school later closes that day too, ⛔ don't add it to SKIP (or it comes back on reopening). At
  adoption, old EXDATEs for days the calendar hasn't scheduled yet are also treated as single cancellations.
- Title / location / notes / alarms / times stay as is (⛔ no rebuild); only the marks, UNTIL, EXDATE and the RECURRENCE-ID
  overrides of removed occurrences change.
- Why not a dynamic section in school_day.toml: events are created at run time on server (Elsa / watchers), which can't
  edit repo config; the relation travels with the resource, so deleting the series on an iPhone removes it too, leaving no
  stale registry.

## Rule (pure code, `plan`)

From today on, an occurrence of a following series appears ⇔ the EXS series (exs-mth / exs-fri **after reconcile**) also
occurs that day:
- EXS closed / holiday / Pro-D (EXDATE) → the activity is removed that day; closure withdrawn (EXS restores it by the
  "two consecutive days agree" rule) → restored too.
- Nothing beyond how far EXS is scheduled (trusted coverage edge, `school-day-coverage.md`) — prefer missing to wrong;
  it appears the day the school calendar is published and EXS is scheduled.
- School-year cut-off: RRULE `UNTIL` = last day of the school year (`school_year_end`); to continue next year, create a new series.
- A removed occurrence that had its own edit (e.g. old holiday shift moved it to Thursday, RECURRENCE-ID) → the override
  is removed too.
- EXDATE / SKIP before today are kept.

## Who maintains it (`calendar.school_day_sync`, school-calendar-watch daily 07:15)

After `school_day._plan` computes each block: `find` looks for marked series (REPORT from school-year start to end ∪ GET
each href in the registry `calendar/school_follow.json` — a series fully EXDATEd from today doesn't show in a time-range
REPORT, ⛔ don't rely on REPORT alone) → `plan` (from the reconciled EXS days) → changes join the same plan (`follow: true`
in `segments`, written after the blocks, same request_id / `expect` signature / read-back).
Notices merge into the per-day line, not a separate one: `12-23(周三):EXS 08:25–14:40、Nature Walk 10:45–11:45、After school
15:00–17:30 → 不上学,这天不出现(…)` ("no school, not shown that day"); the coverage-extension line names the following
activities. Failure semantics as for blocks: before the first write failed, after it unknown; 412 on a following series
(just edited by someone) → re-read and recompute once; write if the notice would look the same; else record `conflict`,
write the rest, report the run unknown / failed (the notice was planned, ⛔ don't report success). Hrefs that were deleted
or unmarked are dropped from the registry; reads / writes under a file lock.
A COUNT series is cut off at its last occurrence (⛔ not stretched to year end); an individually edited occurrence moved
onto a no-school day → the override is removed and the original day is judged by the rule.

## Decided at creation (decision subgraph school-follow)

`calendar.create_recurring` runs the subgraph before PUT (`APP`, only via `adapters/flowgraph`), params `follows`
(auto / exs / none, default auto) and `source` (exs / klasso / school_mail / teacher / chat / other: where the arrangement
came from, filled by Elsa from the message source):

<!-- flowgraph:school-follow -->
```mermaid
graph TD
    START --> rules
    fallback --> END
    judge -.-> fallback
    judge -.->|decided| END
    rules -.->|ask| judge
    rules -.->|decided| END
```

- **rules** (code): an explicit `follows` is obeyed; not weekly on EXS school days, or not entirely within that day's
  school hours (exs-mth 08:25–14:40 / exs-fri 09:00–14:45) → don't follow; within school hours and a school source
  (exs / klasso / school_mail / teacher) → follow; the rest (school hours, unknown source) → judge.
- **judge**: local model via runner (`school-follow-judge`, registered in `config/agent_uses.toml`) answers only
  `{"school": bool}`; no answer / not a bool → fallback.
- **fallback** (code): a weekly arrangement within school hours = time the child is at school, so it follows.
- When following: `holiday_shift` no longer shifts (the activity just doesn't happen); UNTIL is pulled to year end (COUNT
  replaced by UNTIL); no-school days by the **current** EXS series are written as EXDATE + SKIP; the receipt carries
  `follows` / `follow_by` / `follow_why` / `skipped`, read-back checks marks and EXDATE; the href is registered.
- Decided to follow automatically (rule / model / fallback) but can't (EXS series not built, start after year end, not
  weekly on school days) → create as an ordinary series, stated in `follow_why`; only an explicit `follows=exs` is refused.
  Unreadable school-day config likewise (⛔ don't block unrelated recurring events). Same request_id retried and hitting
  412 → on read-back the marks / EXDATE / overrides in iCloud are authoritative (either direction: followed last time and
  not now, or the reverse; recomputing could misreport because the model changed its mind); if the stored series follows,
  register it.

## Migration / after the fact: `calendar.school_follow` (uid)

Marks an existing series and reconciles at once with the current EXS series: only timed series weekly on EXS school days;
existing EXDATEs from today on no-school days count as automatic removals (into SKIP), those on school days are kept as
single cancellations; UNTIL pulled to year end; overrides on no-school days removed. If-Match, 412 = failed; read-back
checks semantics. To replay a fake closure use dry-run only (the school group includes Sam).

## Off-the-shelf evaluation

- Candidate 1: iCloud / iOS features — events have no "follow another series" relation.
- Candidate 2: python `icalendar` + own registry (JSON / toml). Maintenance: active; license: BSD; security: local
  library; but the registry is separate from the resource (it survives deleting the series on an iPhone), and the repo
  already has `ics.py`, so another dependency only changes the syntax.
- Candidate 3: RFC 5545 `X-` properties in the resource + repo `ics.py` / CalDAV channel + school_day reconcile.
  Maintenance: in repo; license: —; security: same as existing write capabilities, no new outbound.
Conclusion: build it (candidate 3): the relation travels with the resource; the criterion must be school_day's reconciled EXS
days (same closures / coverage edge / two-day rule); write channel, idempotency and read-back exist already.

## Source of truth and periodic checks

- Relation = `X-GIDEON-FOLLOWS` on the iCloud resource; which days have school = the EXS school-day series (its source of
  truth: `school-day.md`).
- Reconciled daily at 07:15; service-health watches school-calendar-watch exit 0.

## How changing facts are derived

- School year end = `school_day.school_year_bounds` (`school_year_end`, September boundary); school hours = block times in
  school_day.toml, changing them changes the judgement.
- The only follow group is exs; to "follow After school" add a group in `[follow]`.

## Agent fallback

The local model is asked only for "within school hours, unknown source" (is it a school-organised activity); if everything
fails, follow by school hours (cost of one too many: hidden once on a no-school day, when there'd be no school activity
anyway). Reconcile itself is all code.

## What will change / failure handling

- Teacher says no activity one day: `calendar.cancel_occurrence` (not added to SKIP, not restored). Stop following the whole
  series: no "unfollow" capability yet; for now `calendar.delete_series` and recreate (`follows=none`).
- If iCloud ever drops `X-` properties: read-back reports "no mark" → capability unknown; reconcile doesn't see the series
  (no longer maintained, never wrongly edited).
- New school year: following series stop at year end; recreate after term starts (creation judgement attaches them again).
