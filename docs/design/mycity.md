# MyCity community-course watcher

Mia is registered for community classes with City of Example City (MyCity account; registration system PerfectMind /
Xplor). Requirements for the agent: (1) registered classes go into the family calendar; (2) cancellations / time /
location / room changes are sent to the "Mia课程通知" (Mia course notices) group via Elsa; (3) future registrations are picked up automatically; (4) Alex
can subscribe to open-spot alerts for a full class (cancellable).
Scripted login = username -> password -> email verification
code (OTP) sent to Hotmail. There is no long-lived API key / token.
Calendar reconciliation, change alerts, open spots, login cadence, state: see `mycity-calendar.md`; flow diagram of one round and reconciliation: `mycity-flow.md`.

## Reuse evaluation (`workflow.reuse-before-build`)

- Rejected: official open data (no "my registrations" API; api.city.example is the front end's own, login required);
  HA / HACS / open-source scrapers (public schedules only, no parent-side integration); confirmation emails from
  communication@examplerec.example (sent once at registration, not reliably on changes; corroboration only); browser automation (passkey, brittle; `workflow.api-before-browser`).
- Built: ForgeRock AM REST login + the front end's data API, standard library only, reusing the deals Hotmail OAuth,
  calendar-same criteria and calendar write capabilities. Password only in the server secrets table; tokenId / cookies /
  codes only in one run's memory; only login.city.example / api.city.example contacted. Shape changes raise "unrecognised".

## Source of truth

The MyCity "My courses" API `GET https://api.city.example/api/v1/mycommunity/myactivities` (header `Authorization: <raw tokenId>`).
Scheduled job `mycity-watch` on server logs in once a day and diffs by course number against the last snapshot.
If fetching courses returns HTTP 400 after a successful login, `watch.log` records the request shape (method, URL,
query keys, explicit header names, whether there was a body) and a masked excerpt of the response body. Diagnostics
omit credentials, session values and personal data; a body over 16 KiB or nested too deeply logs only its length and
why it was omitted. The alert still carries only the status code and failure class.

### Login (`login.py`)

ForgeRock AM REST: `POST https://login.city.example/am/json/realms/root/realms/cor/authenticate`, header
`Accept-API-Version: resource=2.1, protocol=1.0`, default tree. Observed: empty body -> NameCallback -> submit username ->
PasswordCallback -> submit password (the city emails an OTP to Hotmail) -> OTP step -> `tokenId`. The load balancer
needs a sticky cookie: one in-memory CookieJar per login. Sessions idle out after 30 minutes / last at most ~2 hours;
log out with `sessions?_action=logout` when done.

- Each input type is submitted at most once per login. Two inputs of the same type in one step, callbacks / their input
  / output with unexpected shapes, a delivery-method choice without email, a new-password prompt
  (ValidatedCreatePasswordCallback, or prompts mentioning New / Confirm), being asked for the username again before the
  password was submitted -> unrecognised (never guess; asked for the username again after submitting the password = password rejected).
- Password rejected (401) -> record the sha256 of the value actually submitted; while the secrets table still holds that
  value, never log in again (not even with `--force`) until Alex changes it (avoids account lockout). If it cannot tell
  which value it was -> retry after one day (`--force` waits too).

### Verification code (`otpmail.py`)

Reuses the deals Hotmail OAuth (secret `deals-hotmail.refresh`, read-only, never written back; does not wait for the
deals 30-minute cycle). After submitting the password, open IMAP on demand and poll Inbox and Junk every few seconds
(Junk failing does not affect Inbox; if old Junk mail was not seen before the password was submitted, no code is taken
from Junk this run): sender @city.example, subject explicitly says verification code (observed: "Verification code for
MyCity login"; a bare "code" is not enough), the topmost `Authentication-Results` is `dkim=pass … header.d=city.example`,
server receive time after the password submission, and the mail was not there **before** the password was submitted
-> extract the code from the body. Only mails failing authentication -> `unsigned` failure. Used codes are recorded by Message-ID hash (else folder + UIDVALIDITY + UID) and
never reused. Subjects never go into logs (they may contain the code).

Narrow write path (requirement: delete the code mail once used): only after the code is accepted (tokenId obtained),
`UID MOVE` exactly "@city.example + code subject + the UID used this run" to the folder flagged `\Trash` (Outlook.com
calls it `Deleted`; never guess by name: a plain folder named `Deleted Messages` also exists). Before moving, check
UIDVALIDITY and re-read that UID's sender / subject / Message-ID; afterwards read back that UIDVALIDITY is unchanged and
the UID is gone from the source folder. Never EXPUNGE, never touch other mail. Code rejected -> the mail stays (it may not be a code mail at all).
The deals Hotmail archiver should not ingest this mail: handed to gideon-deals.

### Data shape (`courses.py`)

A list with one row per session (including past years): `CourseBarcodeNumber`, `ActivityDate`, `StartTime` / `EndTime`
(HH:MM in the family zone), `EventName` (upper case + " - age group"), `VenueName` / `VenueAddress` / `VenueDetails`
(room), `ClientName`, `URL`, `ID` (EventId). Holiday weeks have no row. Rows are merged by course number (two family
members in one course number = one course, title carries both names; observed: one course number can have two EventIds,
with two rows at the same time on an overlapping day in different rooms -> pick one by content and take the link from the
last session, never dependent on response order). Any unrecognised row (full-string validation of dates / times;
"10:00 PM" never truncated to morning) -> the whole payload raises `ParseError` (never silently skipped).
Only courses whose last session >= today are tracked. Calendar title 「Mia <course name>」; push text writes dates as
「1月12日」 (Jan 12; the plain-language gate blocks "1/12" as a path).

## Inferring changing facts

- Which courses Mia has and their times / locations: always from the API, never hard-coded; course number is the key.
- "Today" and session times use America/Vancouver (`gideon.timeutil.home_tz`).
- Login tree steps / prompts: recognised by callback type + prompt text; an unrecognised step shape (types and prompts only) goes into the alert.

## Agent fallback

API redesign: first unwrap in code (an extra `{"data": [...]}` layer: unwrap only if exactly one recognisable list;
two recognisable lists -> unrecognised, never delete calendar entries based on the wrong one; also not unwrapped when
another non-empty unrecognised list sits beside it; a single empty list = everything withdrawn). Only if still
unrecognised does the raw text go to `gideon.agents.runner` to read the course list. Before sending, strip name /
contact / address / notes / account / child keys (venue keys kept), replace family names (registered in
`config/actors.toml` + the last snapshot) with 「孩子」 (the child), mask emails, then apply the runner's generic masking.
For each model-returned course, course number, first session and start time must appear in the same raw segment; end /
last session / venue are omitted if not in that segment; weekday derives from the first session date; finished courses
are not listed. Labelled "agent-interpreted, based on the MyCity My courses raw text" and sent only to the course group (same `mycity`
category); this path never writes the calendar. Registered as `mycity-watch` in `config/agent_uses.toml`.

## Future changes / failure handling

- Password changed / account locked: a rejected password is tried only once; the system bot tells Alex to update the secrets table; recovery is automatic afterwards.
- No OTP mail after the few-minute wait -> this attempt counts as failed.
- A slot opens at 13:00 every local day (no other daily job on server in that hour); the first cron round logs in
  (13:10). `login.attempt_at` and the next `login.next_at` are stored before the code is requested; old state is
  initialised from the last success. Failures back off 15 / 30 / 60 / 120 / 240 minutes, and an automatic retry also
  waits for the next slot. 2 consecutive failures are reported once; success reports the recovery. A `next_at`
  scheduled under a longer old cadence is pulled back to the nearest next 13:00 (`align_next`: only earlier, and not
  again on a day a code was already requested).
- The service silence threshold `max_silence` measures the exit codes of the 15-minute round (rounds without login
  count too), independent of the login cadence.
- Term change: new-term registrations are picked up automatically; finished courses disappearing are not "cancellations"; if
  all unfinished courses vanish at once, treat it as an API glitch first, and only believe it if the next run is still empty.
