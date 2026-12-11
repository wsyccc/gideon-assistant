# Stale embedded VTIMEZONE in the calendar (gideon-calendar)

**Root cause**: the family calendar's 9 recurring series all have DTSTART as local clock time + `TZID=America/Vancouver`,
but the VTIMEZONE embedded in each resource ends with "fall back to -0800 on the first Sunday of November every year",
while tzdata 2026c has BC on -0700 all year from 2026-03. HA evaluates the embedded block, so from November these series
read one hour late (`calendar.events` showed a piano lesson at 18:15). iPhone resolves the zone by TZID name and is
unaffected. `update_series` (series split) cannot fix this, so it stays disabled.

- `connectors/vtimezone.py`: generates a VTIMEZONE from zoneinfo (offset changes 2000..2050, one-off RDATE observances);
  the evaluator understands RDATE and YEARLY+BYMONTH+BYDAY(n)X(+UNTIL) and raises ValueError on anything else;
  `first_divergence` compares the offsets of two blocks; `replace_vtimezone` swaps only the VTIMEZONE block at text level,
  VEVENT bytes untouched. `ics.events_digest` = digest of VEVENTs (incl. VALARM, excl. X- properties); it must be identical before and after.
- `calendar.fix_timezone uid=…`: find the resource -> historical (2000..now) old/new offsets must agree (else refuse) ->
  no future divergence = noop -> self-check digest -> PUT with `If-Match` original ETag (stop on 412) -> read back and
  verify VTIMEZONE and VEVENT digest. Offline test `tests/test_calendar_tz.py` (old/new blocks identical before
  2026-11-01, diverging at 11-01 09:00Z).
- **Live result (piano lesson, receipt `tzfix-piano-1`)**: PUT succeeded, ETag changed, VEVENT unchanged, but the
  VTIMEZONE read back by GET was byte-identical to the original and HA still read 18:15. **iCloud does not keep a new
  VTIMEZONE sent by the client under the same TZID name** (knowledge card `icloud-ignores-client-vtimezone-on-put`).
  Stopped there: the other 8 series were not touched and we did not fall back to series splitting. The capability stays disabled.
- `calendar.audit_timezone` (read-only, enabled) + scheduled job `calendar-tz-audit` (server, daily 08:20): Bark once
  for resources whose embedded block disagrees with tzdata within the next 400 days and that still have occurrences
  (request_id = hash of the problem set, each batch pushed once; report only, no fix).

## Switch to UTC times (`calendar.to_utc`)

After fix_timezone failed, series are rewritten in UTC: `to_utc_text` only touches DTSTART/DTEND/EXDATE/RECURRENCE-ID/RDATE;
`utc_digest` (times normalised to UTC instants first) must be identical before and after.
Refused: earlier than 2026-03-08, other TZIDs, floating times, non-Z UNTIL, BYDAY etc. that would cross a day in UTC.
The audit only reports blocks referenced by a TZID. Live: the piano lesson went first and HA then read 17:15; the other
8 read back ok, November clock times = October clock times, audit found 0 mismatches.

## Audit auto-converts to UTC; replays no longer keep the job red

When `calendar-tz-audit` finds recurring events on the old time zone it runs `calendar.to_utc` per uid (executor read-back)
and only pushes to Alex if a re-check still disagrees. If the push request_id was already used (executor rejects it as
"already used"), it counts as "already notified": success, exit code 0, so the health light no longer stays red.
Live on server: after converting a dinner event, audit mismatches = 0 and HA read-back matched the other events.

UTC writes for newly created recurring series: see `calendar-recurring.md`.
