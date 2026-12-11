# School source watching + automatic grade inference

## Off-the-shelf options (`workflow.reuse-before-build`)

HA already has the `calendar.exs_xue_xiao_xiao_li` entity subscribed to the official EXS calendar (the ICS published on
portal.exampleschool.example; event `uid`s end in `@portal.exampleschool.example`). That is the off-the-shelf solution,
so no scraper for the EXS website is needed. Only two thin layers are added:
1. filter this official data by grade / campus (HA-expanded events have no grade field; the calendar writes
   `EC`/`MC`/`SC` in summaries / descriptions);
2. periodically diff the data against the previous snapshot and alert only on changes (HA calendar entities keep no
   change history, so snapshots are stored here).

The EXS website's announcement pages have no structured, stably scrapable format (the login-walled parent newsletter
aside). The official calendar is the authoritative published source, and announcement-type changes (closure notices,
etc.) are mirrored into this ICS by EXS (an observed "No School on Oct 30" was an event in the official calendar itself,
not a separate announcement system). So there is no website announcement scraper for now; if announcements and the
calendar ever diverge, hand the website lookup to an agent per `school-sources-and-agent-fallback.md`.

## Grade inference (Kindergarten is never hard-coded)

`school.py`: `ENROLLMENT_SCHOOL_YEAR = 2026` (entered K in 2026-27) + `GRADE_SEQUENCE`. The school-year boundary is
September (`school_year_start`: September onward starts that year's school year). There is no data source for each
year's exact first day, so September 1 is an approximation; the June–August reminder asks to confirm the actual first
day (together with class / school hours, in one reminder). Outside `GRADE_SEQUENCE` (before enrollment / after
graduation) raises `ValueError` — reaching that date means the settings need updating, never a silently wrong grade.

Campuses: Example Christian School has three campuses: Elementary Campus (EC, K–5), Middle Campus (MC, 6–8), Secondary
Campus (SC, 9–12). `campus_for_grade` follows this table; `applies_to_campus` checks summary + description for
`EC`/`MC`/`SC` — no campus mentioned = school-wide event, applies; otherwise only the mentioned campuses. Evidence: a
60-day window of `calendar.events school` showed "EC: Pro-D" / "MC: Pro-D" published separately, and "No School on
Oct 30" described as "No School for EC, MC and SC.", confirming the labeling convention.

## School day or not (`school.day_status`)

For a date: compute that day's grade / campus -> fetch the EXS calendar (window of 120 days before + the day + 3 days
after, covering multi-week breaks) -> keep events covering the day via `covers()` (all-day DTEND is exclusive) -> keep
those applying to the campus and matching `CLOSURE_RE` (`no school`/`break`, case-insensitive) -> any match = closed,
otherwise school is in session (no closure in the official calendar = school day, not "unknown"). It also reads
`last_updated`/`last_changed` of `calendar.exs_xue_xiao_xiao_li` (when the HA entity state changed — **not** when EXS
actually published / edited; HA doesn't expose the upstream ICS Last-Modified, so this is the closest signal and is
labeled `source_checked_at`/`ha_entity_last_updated` rather than "source updated at", to avoid claiming something
unverified).

Source conflicts: if the family travel calendar (iCloud) has school drop-off / pick-up entries on a closure day, report
`conflicts` (without deciding who is right — the family calendar may be planned ahead, or the school calendar may have
just changed). The official EXS calendar is currently the only authoritative source; the public school district
calendar is only corroborating and not compared (`school-sources-and-agent-fallback.md`). So conflicts currently only
check "family plans vs official calendar"; if two authoritative sources ever disagree the structure extends directly
(`conflicts` is a list, not a boolean).

## Periodic fetch + diff (`school-calendar-watch`, server cron)

`services/school_watch/watch.py` runs daily: fetch `school.calendar_snapshot` (a dedicated read-only capability with a
hard-coded 400-day window — the `days` parameter cap of 62 on `calendar.events` is meant for manual queries and also
applies to calls via `Executor.execute()`, see
`knowledge/gideon-dev/capability-param-max-caps-internal-cron-calls-too.md`; same approach as
`calendar.audit_timezone` not exposing a window parameter) -> `events_digest` builds `{uid: event}` -> compare with the
last persisted snapshot (`~/.local/state/gideon/calendar/school_snapshot.json`, overridable via `GIDEON_STATE_DIR`,
which tests use for isolation instead of monkeypatching) -> `diff_digests` splits added/removed/changed ->
`notify_worthy` keeps only those applying to today's grade/campus and matching closure keywords (a new Pro-D is
notified, a cancelled closure too; changes irrelevant to the child's campus are not pushed). Pushed once only when
non-empty (category school, sent to the EXS family group); `request_id_for` is computed from the diff content (the same
diff rerun the same or next day doesn't push again; only changed content counts as new). The first run (no previous
snapshot) only builds a baseline without pushing, otherwise a fresh deployment would report everything as "added".

Family Days `family_days` / school-day blocks `school_days` / activity days `activity_days`: see
`school-family-day.md` / `school-day.md` / `school-activity-day.md`.

Grade filtering uses today's campus. On the day the campus changes (promotion across campuses), events already in the
snapshot that were irrelevant to the old campus would never appear in a diff, so `run()` rescans the whole snapshot for
the new campus when it detects `last_campus != campus`, instead of waiting for those events to change.

Invariants (each locked by a regression test):
1. An unconfirmed push keeps the old digest/campus, so the same diff is retried next run.
2. Fully past events (`is_past`) leaving the moving window are not reported as `removed`.
3. `request_id_for` signs `description` too, so consecutive description changes are not swallowed by idempotency.
4. `CLOSURE_RE` uses `\b` word boundaries (`Breakfast` is not a break).

## New-school-year reminder (June–August, same cron)

The first run in June/July/August each year (state records `last_reminder_year`, once per year): a Bark reminder to the
owner to confirm next year's grade / class / school hours, also reporting whether next year's (from September) calendar
already appears in the fetched events (judged from the same 400-day fetch, no extra request).

## What will change / when it goes wrong

- **Grade promotion / campus change** (Grade 1 next year inside EC; MC/SC years later): computed by rule, no code change;
  only confirmed class / routine changes need manual follow-up (covered by the yearly reminder).
- **EXS changes its summary labels** (drops `EC`/`MC`/`SC` or uses new abbreviations): `applies_to_campus` treats
  unrecognized labels as school-wide (prefer an extra closure alert over a silent miss); `is_closure_event` would miss
  new closure wording (e.g. Chinese 停课) — such cases the code rules can't cover go to the agent fallback per
  `school-sources-and-agent-fallback.md` (wired via `calendar_fallback.judge`).
- **HA calendar integration / entity name changes**: `calendar.events` itself errors first (entity not found);
  `school.py` needs no change, only `CALENDARS["school"]` in `connectors/calendar.py`.
- **Snapshot file deleted**: the next run counts as a first run — no stale pushes, but a real change just before the
  deletion may be missed. Low risk (daily cron; closures are published weeks ahead); not a safety boundary, so the
  hard dedupe gate is not needed.
