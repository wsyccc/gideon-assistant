# EXS parent portal (MySchool) announcement watcher

The school's parent portal `exs.schoolportal.example` (MySchool) publishes announcements (events, parent-teacher meetings, deadlines, forms).
Goal: notice new announcements promptly, never push the same one twice, post a Chinese summary (time and place / deadline / what parents must do) to the "EXS" family Feishu group (no direct messages to individual parents); dates only yield calendar suggestions.

> Graphs and entry graphs: continued in `exs-watch-flow.md`.
## Existing-solution review (`workflow.reuse-before-build`)

- A: portal emails (only a "new announcement" hint, no body); B: official API (none for parents); C: HA / HACS (none).
- D: reuse the Klasso approach (CDP drives a logged-in tab in the dedicated ego instance on friday and calls the page's own `/graphql` from inside it).
  Maintenance: the GraphQL shape is the portal's; changes trigger alerts. Licence: CDP is a public protocol, client reuses `services/klasso_watch/cdp.py`.
  Security: the password never enters Gideon; login state (after SAML only a session-scoped `PHPSESSID`) lives only in the dedicated instance, ⛔ cookies are never read.
- Decision: build it, reusing Klasso's cdp / state / retries / Feishu push. A, B, C cannot provide the body; D is the only path.

## Source of truth and cadence

Source of truth = the portal `/graphql` (below); scheduled job `exs-watch` (see "Schedule").

In-page `fetch('/graphql', POST)` (batched array body), operation `getRecipientAnnouncementsForListView`, variables `boundary{offset:0,limit:100}`,
`filter{publishedOnOrAfter:null,publishedOnOrBefore:null}`, querying `my.recipientAnnouncements`: `id subject body(full HTML) attachments{total results{id name url}}
isReadInPortal authorLabel{content} publishedDateTime tags{label{content}}` (verified to return the full set; introspection disabled; querying does not mark as read).
⛔ Only `query` is sent (asserted in code); no mutations.

Body HTML -> text with stdlib HTMLParser (also collecting `<img src>`). PDF attachments (`files.schoolportal.example`, unsigned, plain GET) -> text via pypdf (no pdftotext on server;
pypdf image extraction raises without Pillow — caught; pypdf logging set to CRITICAL). Images only over https from allow-listed domains (`files.schoolportal.example`, `*.amazonaws.com`, `cdn.smore.com`).
Per announcement at most 8 images, ≤6000 chars per PDF, ≤12000 chars total.

## Flow

1. `fetch_real`: tunnel -> `cdp.owned_tab` opens its own tab (always closed) -> navigate to `/content/common/dashboard.php`. Not on the exs domain / redirected to the login page = login lost; graphql non-200 / non-JSON / no `data` also counts as login lost.
2. Compare with state; only new ids are processed; **first run only records a baseline**. At most 4 per run (image reading is slow), oldest first by publish time.
3. The model reads body + PDF text + images and outputs `title/summary/todo/deadline/calendar/images`; image `useful` judgement as in Klasso.
4. Push: see "Notification exit" below; each image uploaded once and its `image_key` reused; key-based dedupe, read-back = non-empty `message_id`; send outcome unknown -> recorded as unknown, not resent.
5. Calendar: the push says "suggest adding to the family calendar (not written automatically)"; events already on the calendar are not suggested again (`calendar-same.md`; a deadline is not an event date). Exception: school family days — `family_cal` recognises them from the original text (title + body + PDF text) and writes an all-day event; the push says "added to calendar" (`school-family-day.md`).

## Login loss and alerts

Login loss and fetch failure alert the owner only after 2 consecutive runs (`klasso.ops`; log in again to EXS in the dedicated window on friday), once a day per kind.
The cookie is only a session-scoped `PHPSESSID`, which is why every run logs in (below).

## Schedule: once a day + login module

The portal session cannot be kept alive, so the watcher runs once a day at 10:00 local and always logs in.
- cron `0 17,18 * * *` (server runs UTC; one hits in summer, one in winter). `watch.should_run` checks 10:00 in America/Vancouver; the other run exits 0 (no login, not a failure). `max_silence = 26h`. `watch.lock` flock prevents overlap.
- Each run: open tab -> `session.login` -> read back dashboard + graphql total>0 -> fetch announcements -> push new ones -> close tab. Login failures use the alert above (once a day per kind). No re-login budget is needed with one login per day.
- **Login module** `services/exs_portal/session.py`: `login(page)`, `ensure_logged_in(page)` (reuse if alive, else log in), `graphql_raw(page, body)` (read-only query), `probe_total`. Any other portal feature (meeting booking, homework, attendance, schedule, consent forms) imports it, ⛔ no separate login code. Form fields `#login_user_email` / `#login_user_password` / `#login_login`; see knowledge card `exs-portal-login-form`.
- Built here (no library for this site); form / success-check changes touch only session.py constants.
- A still-alive session makes `/auth/login` redirect to the dashboard with no inputs; `login` treats "dashboard + graphql total>0" as logged in. The form-filling path is unit-tested only.

## Deriving facts that change

- The portal GraphQL shape / domain may change: only the single `QUERY` depends on it; any unexpected response is alerted as "login lost or API changed", never silently treated as "no new announcements".
- "Today" is computed in America/Vancouver so the model can resolve relative dates such as "next Wednesday"; deadlines / event dates are read from the text by the model, code does not guess.

## Agent fallback

Summaries go through `gideon.agents.runner.run_agent` with the default chain Qwen -> Codex -> Claude (images sent only when needed); registered as `exs-watch` in `config/agent_uses.toml`.
Output must be JSON with `title` and `summary`; invalid / chain unavailable -> no raw text pushed, not marked seen, exit code 1, retry next run, ⛔ never fabricate a summary.

## What may change / what to do when it breaks

- Portal redesign / graphql shape change: fetch failures alert; check `~/.local/state/gideon/exs/watch.log`, update `QUERY`.
- State file deleted: treated as a first run, baseline rebuilt (old announcements are not re-pushed).

## Notification exit

Pushes go through `notify.owner_push` (category=exs); the watcher no longer talks to Feishu itself; see `docs/design/notify-feishu.md`.

**Everything goes to the "EXS" group**: category exs is bound to a dedicated group `chat_id` (same group binding as `school_cache.toml`). Each announcement is sent once (no `to`, rid `<rid>:group`), no direct messages; delivered only when read-back confirms it is in the group. Old state `sent=["alex"]` is resent to the group next run. Ops alerts still go via `klasso.ops` to the owner only.

## Read-only gate

Every `session.graphql_raw` call passes `assert_read_only`: operationName allowlist (`ALLOWED_OPERATIONS`) + must start with query + no mutation / subscription; violations raise ValueError and are never sent to the page. The read-only portal search capability is in `docs/design/school-search.md`.
Search reads (`fetch_all_with_page`) page by offset up to total; missing / invalid total = "not fully read" (partial=true), never finishing early.
Pages are deduped by announcement id; overlap between pages (new items added at the head while paging) counts as "not fully read" (total=None -> partial=true).

- School content cache: every announcement seen each run (including the first-run baseline) + PDF text of new announcements is ingested via `school_cache.ingest` into the NAS database (never raises); see `docs/design/school-cache.md`.
- Cache write order: new announcements are ingested only after `gather` has attached PDF text; all other announcements are ingested first each run, so "body first, attachment later" never creates two versions.
