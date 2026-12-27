# School activity days as all-day family calendar events

Goal: school activity days (Grandparents Day, Hero Day, field trips ...) appear on the family travel calendar as all-day
events. School Family Days are handled by `school-family-day`; this covers the rest.

## Flow (`src/gideon/school_activity.py`, run once a day by school-calendar-watch)
1. **Sources**: `school.calendar_snapshot` (the official EXS calendar subscribed in HA) ∪ `school_keydates.fetch_issues`
   (Upcoming Key Dates in the school newsletter; items like Hero Day only exist there). Every campus used within the
   window is read, including the MC newsletter when the window crosses into the next school year. Newsletter events carry
   `published` (the issue's publish date).
2. **Recognize (code, `is_activity`)**:
   - Campus by that day's grade (`school.grade_for_date` -> `campus_for_grade`), `applies_to_campus`:
     `MC/SC: Christmas Concert` does not count;
   - titles naming grades (`grades_in`: K / Kindergarten, K-5, K–Grade 5, Gr. 1, Grade 4/5, Grades 3-5) must include the
     child's grade: `Gr. 5 Field Trip` no, `K-5 Grandparents Day` yes;
   - not a closure (`is_closure_event` / `possibly_closure_event`), not a Family Day (`school_family_day.KEYWORD`);
   - the name hits the `ACTIVITY` allowlist (Field Trip / Concert / Matinee / Grandparents / Performance / Night / Fair /
     Pajama / ... or a generic "X Day") and misses `EXCLUDE` (Pro-D, Last / First Day, in session, Report / Published,
     Conference, Screening, Retake, EL, AGM / Meeting, Remembrance / Poppy, statutory holidays ...).
   - Multi-day all-day entries expand over weekdays in [start, end); longer than `MAX_SPAN_DAYS` is skipped (usually a
     break / term).
3. **Merge**: one event per day. Names on the same day merge by word sets ("K-5 Grandparents Day" ⊂ "Grandparents Day and
   Christmas Matinee (1:00pm)" -> keep the latter); disjoint names are all kept, joined alphabetically with " / ". The
   family-facing title format is fixed in code; notes = fixed text + all original entries.
4. **Reconcile (`sync`, steps run by the calendar reconcile subgraph `calendar-reconcile.md`)**, state `~/.local/state/gideon/calendar/school_activity.json` (`days`: date -> uid / rid /
   title / notes / status; `missing`: first day it went unseen):
   - New day -> `calendar.create_event` (all-day, `dup_scope=same_day_all_day`), request_id
     `school-activity-exs-<YYYYMMDD>-<hash of title+notes>`: rerunning after lost state = executor replay; the UID is
     derived from the request_id, so no second event. If we previously deleted the event for that rid (delete receipt
     succeeded / unknown) -> switch to `-r2`.
   - Title / notes changed -> `calendar.update_event` (scope=series, uid unchanged), request_id
     `school-activity-upd-<uid>-<edit count>-<content hash>`. The edit count matters: in A->B->A->B the second ->B must
     not replay the first receipt (the calendar would stay A while state says B).
   - Gone -> record `missing`; `calendar.delete_event` only after **two runs on different dates** miss it (a one-day HA
     subscription glitch deletes nothing). A moved day = create the new day immediately, delete the old one later.
   - **Per-item window protection**: state `items` records each original entry's source / publish date. An item sourced
     only from a newsletter whose issue has reached the `school_keydates.LOOKBACK_DAYS` window edge slid out of the
     window — the school did not withdraw it — so it is carried back (`carried`) before reconciling, and another item on
     the same day cannot "edit" it out of the title. Judged by **the day it first went unseen** (whole-day absence uses
     `missing`): an item that vanished while inside the window is a real withdrawal. Rounds with an unreadable /
     incomplete newsletter never refresh `src` / `pub` / `items`. `exists` days also record and carry `items`; a re-create from `exists`
     records the union of the old record and what was seen this time. Old state
     without `items` is inferred from the notes + day-level `src` / `pub` (prefer keeping over wrongly deleting).
   - Newsletter unreadable (`KD.Unavailable`) or unrecognized rows -> create only, no update / delete (unknown ≠
     withdrawn; same freeze as school-day reconciliation).
     **The same item withdrawn by the school calendar is not restored** (criteria in `school-watch-flow.md`).
   - Before creating, read that day's family calendar (`calendar.events`, read-only, `covered_by_other`): if **every**
     item that day is covered by an all-day event **someone else** created (title + description contain one of the
     item's original names, e.g. a hand-made Grandparents Day event) -> status `exists`; covering only one item -> create
     anyway; timed events (a 7pm concert, a trip) don't count. Not fully covered but someone else's all-day title is
     close to ours (`blocked_by`, the pre-write dedupe would block) -> don't hit dedupe; record "cannot write: ..."
     (keeping both needs an explicit request). "Someone else" = not a uid tracked in state (our own leftover from lost
     state counts as existing). Calendar unreadable for that day -> skip, record failure, retry next run. `exists` is
     re-checked every run: the other event deleted / a new uncovered item that day -> create.
   - Dedupe hit (same / similar all-day name that day) -> status `exists`: don't create, don't edit / delete it.
   - failed -> `-r2` / `-r3`, stop after three (a content change gets a new id); unknown is never retried (treated as
     written, still tracked); update / delete failing 3 times -> stop tracking.
   - Days before today are left untouched (kept as history).
5. **Notify**: no push (the shared calendar already notifies phones); one log line per day in
   `calendar/school_watch.log`.

Dev / dispatch sessions (`GIDEON_DISPATCH_SESSION`) only print the plan (dry-run); cron writes for real. Readback lives
in the create / update / delete capabilities.

## Off-the-shelf options
- Option 1: subscribe to the EXS calendar directly (iCloud subscribed calendar). Maintained by Apple, no new
  credentials. But it brings in SC / MC / other grades, Pro-D and report releases, and lacks newsletter-only items like
  Hero Day; only activity days relevant to the child are wanted.
- Option 2: let a model judge each entry. Existing runner; public content. But the criterion is untestable and may flip
  day to day -> events edited / deleted back and forth, with daily notifications.
- Option 3: stdlib `re` allowlist + exclude list + grade parsing. In-repo, local, no new dependency.
Decision: option 3 — the criterion must be stable and testable (calendar edits / deletes follow it), the source
connectors already exist, and unknown new names usually contain "Day", which the generic "X Day" rule catches.

## Sources of truth and monitoring
- Truth: the official EXS calendar (HA subscription) and the EXS parent-portal newsletter (school_cache); for writes, the
  iCloud family travel calendar + executor receipt store.
- Monitoring: school-calendar-watch cron and service-health (errors exit 1 and are picked up).

## Facts that change
- Grade / campus are computed from the date (`school.grade_for_date`); criteria switch automatically on promotion; K / EC
  are never hard-coded.
- "Today" uses the family time zone; only the next 400 days are considered.

## Agent fallback
No model calls. Unrecognized entries = not written; entries that look like closures still go to the existing
school-calendar-watch agent fallback.

## What will change / when it goes wrong
- A new school name missing from the allowlist (without "Day"): add it to `ACTIVITY` with a test. Something written that
  should be excluded: add it to `EXCLUDE`; it is deleted after the two-day confirmation.
- Hearing Screening, Photo Retake and Parent-Teacher Conference are currently not activity days; remove them from
  `EXCLUDE` if wanted.
- Activities with a time (Concert 7:00pm): the requirement is all-day; the time stays in the title.
- Wrong write: fix the criterion and the next run edits / deletes automatically; manual deletion also works (the same
  content is not recreated unless the school changes it).
