# School-day blocks: schedule only as far as the calendar is published + two-day confirmation for revocations

Companion page to `school-day.md`. Problem it solves: the HA-subscribed EXS calendar is only published about a month
ahead, but the recurring series ran for the whole school year, so blocks were scheduled through the winter break and
`school.day_status` reported school days that were actually breaks. Separately, a partial snapshot could revoke existing
closures / Family Days. Design decision: **prefer missing to wrong** — days the snapshot does not cover get no blocks,
and a second calendar source is added (breaks must be recognized).

## How (`src/gideon/connectors/school_day.py` / `school_keydates.py`)
- **Schedule only up to the trusted coverage boundary**: `trusted_until` walks forward from today over days covered by
  calendar events (any campus, HA calendar ∪ school newsletter) and stops at a gap of 14+ days (a lone far-away entry
  does not mean the calendar is published that far); series UNTIL = min(boundary, school-year end); nothing beyond it.
  Extensions under 7 days are deferred (fewer notifications); an extension posts one line "scheduled through X" in the
  EXS group, with closures in between merged into ranges.
- **Second source: newsletter Upcoming Key Dates** (`school_keydates.py`): EC newsletters (school_cache source=exs, title
  contains EC + news; filtered by title with `Cache.titled` — no row cap, full body. A capped `search` of the latest 60
  once missed newsletters inside the 120-day window while reporting success) list upcoming key dates at the top (winter
  break, return to school, activity days). Parsed by code (never a model): parseable rows after the header, year
  inferred from the publish date; newer issues override the date range they list, older issues only fill outside it
  (overlapping days trimmed, tails kept), and same-named items move to the newer dates. Early Learning items are
  skipped. Output has the same shape as calendar events; closures still go through `closure_basis`; `school.day_status`
  uses it too. DB unreadable = one source fewer.
- **Revocation needs two consecutive consistent days**: an existing EXDATE (`ex:<date>`) / Family Day override
  (`fam:<date>`) from today within the boundary that the snapshot no longer supports, or a shrinking boundary (`cov`),
  is a revocation candidate. The first sighting is recorded in `calendar/school_day_obs.json`; it is revoked only if it
  was already a candidate on an earlier day and every day since (reappearing or a missed run resets the count); the
  boundary shrinks only to the farthest boundary seen during those days. Only calls with `observe=true` record
  observations (the production reconciliation in school-calendar-watch; manual runs / dev sessions don't).
  Newsletter DB unreadable (`KD.fetch` raises `Unavailable`; never treated as "not in the newsletter") -> nothing is
  revoked and nothing recorded. Adding closures / Family Days / extending the boundary takes effect immediately.
  Existing exceptions beyond the boundary are kept as-is.
- Consecutive closures (only weekends between, same basis) merge into one line, e.g. a whole winter break.
- **One unrecognized row no longer drops the rest** (previously parsing stopped at the first unparseable row and later
  closures were silently lost): after the header, a row that is not recognized but *looks like a date row*
  (`DATEISH_RE`: month + day / day + month / weekday + number / `13/11` / `2026-12-15`; or the right shape with an
  impossible day such as February 30th) is skipped and recorded as unrecognized; a non-date row (the next subheading /
  body text) ends the list. Unrecognized rows make that issue an **incomplete source** (`KD.newsletter_events` /
  `fetch_issues` return `[{title, published, ext_id, lines}]`): its events still add closures (with `partial`), but its
  date range and titles never trim / override the older issue (the unrecognized row may be a closure the older issue
  listed). Unrecognized rows of an older issue that fall inside the coverage of newer complete issues are ignored
  (otherwise one old newsletter would freeze revocations for months). Rule: Key Dates are sorted, so a row's possible
  days = [previous recognized start (or publish date), next recognized start]; the last row, or a row that looks like a
  range (to / through / from…onwards / week / break, a dash between days, two or more days — times don't count;
  continuing wording like "reopens" counts; broken sort order counts), or days readable from the row itself (month +
  day, both readings of 13/11, ISO) widen the range to unbounded -> not covered. Both ends are compared: the range must
  be continuously covered by the **union** of the newer complete issues' recognized ranges. Days before today don't
  count (reconciliation only revokes from today; `fetch_issues` receives today). With any incomplete newsletter, **no
  newsletter extends the boundary** (including earlier complete issues — the unrecognized row may fall in their range),
  and like an unreadable newsletter it **freezes revocations and records nothing**; the dry-run plan carries
  `newsletter_incomplete` and school-calendar-watch logs one line about the unrecognized Key Dates row (no group push).
  The freeze lasts until a fully recognized new issue arrives -> seeing the log line means fix `LINE_RE`.
- Newsletter template change (header no longer "Key Dates" / row format changed) -> 0 rows recognized (date-like rows
  all unrecognized -> revocations frozen); fix `school_keydates.LINE_RE` / `HEADER_RE`.
- School activity days as all-day events: see `school-activity-day.md`.

## Off-the-shelf options
- Option 1: dateparser / python-dateutil fuzzy parsing of the whole body. Active, BSD / Apache, local; but it picks up
  dates from prose as key dates, and ranges like "Mon to Fri, October 26th to 30th" and year rollover still need custom
  code; a new dependency saves nothing.
- Option 2: model extraction. Via runner; but this is a fixed format code can judge (`workflow.code-over-prose`), and
  models invent dates.
- Option 3: one in-repo regex + header anchoring (`school_keydates.py`). Reads only the school_cache DB.
Decision: option 3 — the format is fixed (same newsletter template every issue), consecutive rows after the header parse
reliably; no new dependency.

## Sources of truth and monitoring
- Closures / coverage: HA calendar ∪ EC newsletters (school_cache DB, filled by daily portal scans); revocation
  candidates in `~/.local/state/gideon/calendar/school_day_obs.json` (deleting it restarts the count; revocation is at
  most one day later). school-calendar-watch reconciles daily at 07:15; the dry-run plan includes `covered_until` /
  `revoke_pending` / `revoked`.

## Facts that change
- The boundary is recomputed daily from the snapshot (no hard-coded dates); newsletter years come from the publish date
  (a listed date more than 60 days before publication = next year).

## Agent fallback
No new model calls: the format is fixed; unrecognized rows are skipped and mark the source incomplete (revocations
frozen, prefer missing); unrecognized closure wording still goes through school-calendar-watch to
`calendar_fallback.judge`.

## What will change / when it goes wrong
- EXS publishes further ahead -> the boundary extends automatically with one line in the EXS group. The 14-day gap /
  7-day step are empirical (`COVERAGE_GAP_DAYS` / `EXTEND_STEP_DAYS`).
- Wrong or missing revocation: check `school_day_obs.json` and `revoke_pending` in the dry-run; in an emergency delete the
  candidate entry (restarts the count) or fix the calendar and wait for reconciliation.
