# Read-only school content search

Requirement: anything in the EXS portal may be read, but queries are strictly read-only. When Elsa is asked a question
like "can students sign up to perform at the Christmas concert", she must look up the portal text and answer
faithfully instead of guessing or saying "no access".

## Off-the-shelf options (`workflow.reuse-before-build`)

- Option A: the portal's / Klasso's own search pages. Not chosen: requires clicking, no stable API, and opening a Klasso
  conversation marks it read.
- Option B: load all content into a vector store first and search it (the school content cache). Out of scope here;
  this does on-demand search first, and klasso_search reads the cache once it exists.
- Option C: reuse the existing `exs_watch` read-only GraphQL fetch + `klasso_watch` CDP / parsers. Free; own code already
  running on server daily / every 15 minutes; security: the login session lives only in the dedicated friday instance,
  cookies are never read, only allowlisted queries are sent, Klasso conversations are never clicked, and query words are
  matched locally only.
- Decision: a thin layer reusing C's fetching and login; A is uncontrollable, B is a separate task.

## Source of truth and how it searches

- EXS: `exs_watch.fetch_real` (login via `exs_portal.session.login` -> read-only announcements query; the portal returns
  everything at once, a few dozen items). Code matches keywords (any word hits; more hits rank higher) against title +
  plain-text body; non-matching items then have PDF attachments downloaded (allowlisted domains, max 12) and their text
  matched; optional since / until filtering on publish date.
- Klasso (reads site APIs; never reads innerText, never clicks): a dedicated tab enables the CDP Network domain and
  navigates the feed page, notifications page and `app.klasso.example/c` in turn, passively capturing the page's own
  requests: `api/person/parent/feed` (feed; body = class + tagged people + text comments; the teacher's note is the first
  comment), `api/person/parent/notifications` (html stripped), ss2_gql `conversations` (each conversation's last-message
  `contentPreview`) and the newest conversation the page opens by itself, `conversation` (full messages). Parsing:
  `services/klasso_watch/klasso_api.py::parse_site_bodies` (pure function). Keys are site ids (`item:` / `notif:` /
  `convprev:<message id>` / `msg:`), accumulated per key in a local cache (≤3000 items), which is then searched.
  Refresh failure (not login) -> search the cache only, with a warning; login expired (not on the feed page) -> fail and
  alert; feed API not captured / shape changed = fetch failure, fall back to cache; missing notifications /
  conversation list / newest conversation = use what was read, warning says the search was incomplete. Both kinds of
  "API unreadable" alert the owner only after `API_MISS_ALERT_AFTER` (2) consecutive refreshes (`klasso.ops`; counter
  `api_miss_streak` stored in the cache file, recorded right after fetching and before ingest, reset by one complete
  read; a single glitch is only mentioned in the warning). At most one alert per day shared with klasso-watch's API alert
  (`ops_alert_once`, shared `klasso/ops_alerted.json`); the body says which call triggered it (request_id / actor /
  principal). If the /c page's conversation list / newest conversation wasn't captured, wait up to `KLASSO_EXTRA_PUMPS`
  more times (wait/2 seconds each) and stop as soon as it arrives (slow Klasso responses used to be missed).
  Opening the newest conversation is Klasso's own page behavior; no other conversation is ever opened.
- Read-only gate: `session.assert_read_only` (operationName allowlist / query prefix / no mutation or subscription),
  applied to every `graphql_raw` call; new read-only operations must be registered in `ALLOWED_OPERATIONS`.

## Facts that change

- No "today" involved; callers pass YYYY-MM-DD. Portal content is mostly English, so Elsa translates Chinese questions
  into English keywords first (stated in the capability help / note).
- Announcement and PDF counts are not hard-coded: fetch all, then filter; at most 12 PDFs are read, the excess is counted
  in `attachments_not_read` rather than pretending it was searched.

## Agent fallback

No model; pure code. No hits -> matched=0 returned honestly; unreadable -> BeforeEffectError, and the note requires the
caller to say it couldn't be found — never invent.

## What will change / when it goes wrong

- Portal GraphQL shape changes: `exs_watch.parse_response` raises a login-type error -> owner alert (via klasso.ops).
- Full Klasso conversations depend on the school content cache; until then only list previews are searched, and the
  note says so.
- Login expired: log in again in the dedicated friday window (same as exs-watch / klasso-watch).

## Implementation details (from reviews)

- Notification dates like "Friday, Oct 23" have no year: when cached, `day` is inferred from the day it was seen (walking
  back to a valid year, including leap days); a failed cache save falls back to the in-memory result + warning and
  removes the temp file.
- Concurrency: the whole read-merge-write is under flock; entries with a newer `last_seen` are never overwritten by an
  older fetch; fetching happens outside the lock; `live` and result dedupe only trust keys actually written this round.
- EXS: pages are deduped by announcement id; page overlap / missing total = partial; PDFs without extractable text count
  in `attachments_not_read`; matched=0 means "not in the portal" only when partial=false and no attachments are unread.
- Legacy web keys (`feed:<time>#n` etc.) are neither migrated nor deleted: they have no site id, and aligning by
  timestamp / index would delete the wrong items; the few duplicates of first-screen API items were cleaned once, the
  rest will not collide again.
- Preview `convprev:<id>` and full `msg:<id>` are both kept, neither deletes the other: a preview may reflect an edited
  newer text, so deleting / skipping either could lose content. Dedupe happens at output (`klasso_api.shadowed`): only
  the full message is reported when both matched, both came from this round's same fetch, and the whole preview body is
  contained in the full text; anything from the old cache or not matching is reported; the cache is never pruned; legacy
  web keys don't take part. Multiple previews per key / multiple copies of one message merge losslessly (if one contains
  the other keep the longer, otherwise keep both; conversation previews split off the title line, keeping names unique
  to each title; other kinds merge whole; a preview matching words the full text doesn't is not hidden), so whichever
  is newer stays searchable; a conversation preview's first line is always the title line (possibly empty), so dedupe
  compares bodies and never eats it.
- Conversation list present but the auto-opened conversation's full text not captured, or any message only has
  contentPreview -> missing reports "newest conversation full text" (empty conversations don't); a message seen first as
  preview then full uses the full text (`parse_captured`); preview-only messages are stored as "conversation preview"
  (searchable, never posing as full text); a non-empty feed / notifications / conversation list with nothing recognized
  = shape changed (treated as unread); zero-width spaces are stripped before matching.
- The school content cache only receives conversation previews here: feed / notifications / full conversations are
  ingested by klasso_watch under its own keys, and writing them again under API keys would duplicate entries.
- Cache bypass: `search_exs_items(pdf_sink=)` hands over attachment text only when **all** PDFs of an announcement were
  read; partial reads never enter the cache.
