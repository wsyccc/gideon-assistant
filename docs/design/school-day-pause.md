# School-day segment end date / pause

> Parent: `school-day.md` (reconciling school-day time slots). How the conflict card's "stop the old one" reaches here: `course-conflict.md`.

A segment (after-school class etc.) may stop after a last day, possibly with the resume date undecided. Segments used to have
only weekday / time, so manual deletions were restored by the daily reconcile.

- Config: on the segment `until = "YYYY-MM-DD"` (last day), `pause = [{from = "YYYY-MM-DD", resume = "YYYY-MM-DD"}]` (empty
  resume = undecided; overlapping pauses / resume not after start → config rejected, reconcile failed).
- Runtime change (decision card "stop the old one from a date" / one sentence to Elsa): write capability
  **`calendar.school_day_pause`** (`segment` + `from` / `resume` alone sets the resume date / `clear`) → override file
  `<state dir>/calendar/school_day_pause.json` (replaces the config's pause per segment) → reconcile at once; if reconcile fails
  before its first write → override restored, failed. With from: an old pause with the same from is edited (shorter or longer),
  overlapping another one = merged (⛔ never drop its non-overlapping days). Readback = override file + the segments written.
  Broken override file → reconcile failed (⛔ not "no pause", which would restore paused slots).
- Scheduling: undecided resume / end date → series UNTIL the day before (⛔ no daily EXDATEs to year end); a pause registered
  after its start → UNTIL the day before the pause (⛔ not yesterday); with a resume date → EXDATE those days (past ones too: the
  series is extended on resume and the gap must not show as class), series reaches the trusted coverage boundary. Paused days are
  not withdrawal candidates.
- Notification: the segment's removed / added days in one sentence, 「After school:12-21(周一) 起暂停(恢复日待定)」 (paused from, resume
  undecided) / 「… 起恢复(每周一二三五 15:00–17:30)」 (resumes from …), ⛔ no day-by-day flood in the EXS group.
- Cancel / shorten a pause: the override records the segment's earlier pause (`was`); days removed for it and no longer paused
  (`Segment.freed`) are **restored in that reconcile** within the calendar's trusted range (config-driven, ⛔ not the "two
  consecutive days agree" rule for withdrawn closures; school closures still apply), and are not withdrawal candidates; an
  undecided pause cancelled / given a resume date → series rescheduled to the boundary at once (⛔ without waiting for
  `EXTEND_STEP_DAYS`). `was` is one-off: deleted when that reconcile succeeds; if unknown, kept for later daily reconciles and
  void `RELEASE_DAYS` (3) days after writing (⛔ keeping it would end the two-day rule and extension stepping for the segment).
- Notification order: the capability dry-runs to compute changed lines, records them in `school_day_notes.json` (with this
  request_id), then writes against the plan signature (record first, as the daily reconcile does); the next
  school-calendar-watch round (07:00 daily) verifies receipts and pushes to the EXS group (`school-watch.md`). The decision card
  shows the result at once.
- Open: `changes()` wording when segment until differs, no lock on the override file, `_retire` deletes the whole series when
  the end date precedes its start, display of the past span when a started pause is cancelled.
- Known limit: once the override file has the segment, its pause in `config/school_day.toml` no longer applies (whole
  replacement); delete the segment from the override file to return to config.

## Existing options evaluated

- (1) delete the occurrences / series by hand in iCloud (the daily reconcile restores them); (2) hard-code in
  `school_day.toml` (needs a release); (3) config + runtime override file + write capability (executor request_id + readback,
  same reconcile).
- Maintenance / security: (3) rules stay in `school_day.py`; the override lives only in server's state dir, broken → reconcile
  failed. License: in-repo.
- Conclusion: in-house — a pause needs the same rules and readback as school-day reconciliation.

## Source of truth and periodic checks

Pauses = `until` / `pause` in `config/school_day.toml` + the override file (a segment there replaces config). Check the
school-calendar-watch log (07:00 reconcile written=0 = nothing restored) and `calendar.events` readback.

## Deriving facts that change

The series runs to min(trusted coverage, end date, day before an undecided pause); EXDATE for days of a dated pause; `was` voids
after `RELEASE_DAYS`; ⛔ no hard-coded dates.

## Agent fallback

No model. The owner's sentence is turned into parameters by Elsa or the conflict card `reply` (parsed to dates only); code
checks them (`new_pauses` / `parse_pauses`).

## What may change / what to do on errors

- Undo: `clear=true` (cancelled / shortened days restored in the same run); change the resume date: send `resume` only.
- Open edge cases: listed above.
