# One exs-watch round = a source subgraph of the entry graph

> Main page `exs-watch.md` (portal reading, login, attachments, summary, schedule); entry graph and processing record
> `msg-entry.md`. Code `services/exs_watch/exs_flow.py` (graph), `watch.py` (criteria helpers, `run` is a thin shell).

## Why

The same school notice often reaches parents two ways: an EXS portal announcement + the teacher pasting it into a Klasso
conversation (in one case Klasso was 9 minutes earlier and the bodies were identical after normalisation). klasso-watch
pushes every 15 minutes, exs-watch pushes again at 10:00 the next day — one thing, twice.

## Flow

<!-- flowgraph:exs-watch -->
```mermaid
graph TD
    START --> load
    baseline --> END
    compose --> entry
    entry --> record
    family --> known
    fetch -.->|failed| fetch_failed
    fetch -.->|ok| scan
    fetch_failed --> END
    finish --> END
    gather --> summarize
    idle --> END
    item_failed --> next_item
    known --> links
    links --> compose
    load --> fetch
    next_item -.->|done| finish
    next_item -.->|more| same
    record --> next_item
    same -.->|new| gather
    same -.->|same| skip_same
    scan -.-> baseline
    scan -.-> idle
    scan -.->|work| next_item
    skip_same --> next_item
    summarize -.->|ok| family
    summarize -.->|retry| item_failed
```

- **fetch / fetch_failed**: fetch with retries (`klasso_watch.fetch_with_retry`); login expired / unreachable for
  `FAIL_ALERT_AFTER` rounds alerts Alex, once a day per kind.
- **scan / baseline / idle**: first run only builds the baseline; new announcements by id, oldest published first, at most
  `MAX_UNITS` per round; everything scanned goes into the school content cache.
- **same / skip_same** (same text across sources): the body of a text-only announcement (no attachment, no images;
  `plain_body`, links not inlined) is **wholly the same** as a message piece in the processing record pushed by klasso-watch
  (`by=klasso`) / a Klasso notification mail pushed by the Gmail fallback (`by=gmail-fallback`) (`ledger.same_hit`: one
  contains the other and the shorter is ≥ `SAME_RATIO` of the longer, ≥ `SAME_MIN` chars normalised, record within
  `CROSS_S`) → not pushed, marked seen, `exs.item:<id>` recorded seen (`same_as` = which path pushed). Announcements with
  PDF / images and long newsletters reaching `BODY_CAP` (only the start comparable) aren't compared; rather push extra.
- **gather → summarize**: attachments + model summary (whole chain down → item_failed: not pushed, not marked, retried).
- **family → known → links → compose**: school Family Day written to the calendar; don't suggest what the calendar already
  has (deadlines and the only date in a summary aren't activity dates); key links extracted by code from the announcement
  HTML (`gideon.actionlinks`: tracking redirects unwrapped, unsubscribe / logo not sent, to-dos get real URLs, "链接"
  (links) section); personal links with credentials don't go to the group, only "去门户看" (see it in the portal) (the EXS
  half; DMing Alex and the Klasso half are separate work).
- **entry**: push via the entry graph (`msgentry.flow.run`, source `exs-watch`, key `exs.item:<id>`, entry rid `exs-<id>`).
  Executor request_id: never failed = `exs-<id>`, failed n times = `exs-<id>~<n>` (`--forget` replays insert `~r<time>`)
  (the executor only replays the last result for a request_id, so re-pushing under the same id would fail forever); unknown
  counts as delivered and isn't re-pushed. A failed push is kept in the processing record and re-pushed as is next round;
  pushed but crashed before marking seen → the entry graph says dup.
- **record**: delivered → mark seen; only confirmed delivery (succeeded; unknown may not have arrived, not evidence) records
  body pieces `by=exs` (klasso-watch checks `exs_covered` before pushing, so the reverse direction also yields one); not
  delivered → record who got it + retry count (`tries` in `seen.json`), exit code 1.

## Duplicate-processing self-check

1. Who reads the same thing: exs-watch (portal announcements), klasso-watch (teacher pasting into a conversation),
   gmail-watch (Klasso notification mail fallback; EXS portal mail only says "new announcement", body not pushed).
2. The three reconcile bodies in the processing record: EXS ↔ Klasso by whole-text sameness (both directions), Klasso ↔
   Gmail fallback by pieces as before (`msg-entry.md`).
3. Unrecognised (partial paste + teacher's own words, rewrite, same topic only) are pushed separately — in real samples
   such overlap was only 16%–35%, treated as different things (rather push extra than miss).
4. Replay tests `services/exs_watch/test_flow.py`: Klasso first → EXS not pushed, EXS first → Klasso not pushed, control
   (no shared record) 2 pushes, partial paste / sign-off boilerplate still pushed, attachments not compared, outside the
   window pushed.

## Off-the-shelf evaluation

- Candidates: ① exs-watch looks up the Klasso cache by title keywords before pushing (patchy, fooled by rewrites); ② a text
  similarity library (rapidfuzz / simhash); ③ join the existing entry graph + whole-text sameness in the processing record.
- Maintenance: ③ reuses entry graph and ledger, no new dependency; ② needs a pinned dependency, and a "same topic"
  threshold tends to swallow genuinely different notices.
- License: LangGraph MIT (pinned); rapidfuzz MIT. Security: ③ no port, nothing leaves the host, ledger 0600.
- Conclusion: build ③ (substring + coverage ratio): in real samples the same notice = identical after normalisation, so
  substring is enough; fuzzy similarity would only swallow more.

## Source of truth and periodic checks

The EXS portal / Klasso remain the source of truth; if the processing record is lost each path falls back to its own id
dedup (extra pushes, no misses). `service-health` watches exs-watch as before.

## How changing facts are derived

Criteria and time windows are code constants (`ledger.SAME_RATIO` / `SAME_MIN` / `CROSS_S`), ⛔ don't copy the numbers into
docs; "now" is `time.time()` (injected in tests).

## Agent fallback

The graph calls no model; summaries go through the runner's standard chain, all failing = item_failed (not pushed, not
marked, retried). Sameness is all code.

## What will change / failure handling

- Teacher's version rewritten too much to recognise → one extra push; tune `SAME_RATIO`, replaying real pairs from the
  school content cache first.
- To replay one item: `watch.py --forget <id or first 8 chars>` (removes seen / sent / retry count / record key, and uses a
  replay id segment so it really resends).
