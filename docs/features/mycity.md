+++
id = "mycity"
title = "MyCity community-course watcher: Mia's registered courses into the family calendar / change alerts / new registrations / open-spot alerts"
summary = "server logs in to City of Example City daily at the 13:00 local slot to read registered courses, diffs by course number against the snapshot and follows changes into the family calendar; reads the public page every 15 minutes for open spots; a used verification-code mail is moved to Trash."
expert = "gideon-calendar"
paths = ["services/mycity/**"]
design = ["docs/design/mycity.md", "docs/design/mycity-calendar.md", "docs/design/mycity-flow.md"]
tests = ["services/mycity/test_login.py", "services/mycity/test_otpmail.py", "services/mycity/test_courses.py", "services/mycity/test_spots.py", "services/mycity/test_watch.py", "services/mycity/test_flow.py"]
+++
- Login only talks to login / api.city.example; tokenId / verification code stay in memory, logout after use; each input is submitted once; a rejected password stops logins keyed on the pre-login sha.
- On HTTP 400 from "My courses", record the request shape and a masked response excerpt. State `login.next_at` records the next slot; failure backoff never opens a slot early.
- Verification mail: recognised only if the subject explicitly says it is a code; only after it is accepted is it UID MOVEd to \Trash and read back, never EXPUNGE / touch other mail; refresh token is read-only.
- Flows are graphs (`mycity-watch` / `mycity-calendar`). The calendar is reconciled against the ledger: when the signature changes, create the next generation then delete the old one; an unknown result is verified by reading the calendar, ⛔ never assumed successful.
- Changes to claimed courses (added by Alex) go to the `course_change` subgraph.
- failed -> `-rN`, at most 3 times; unknown / running are never rewritten, reported once; push text passes the plain-language gate, raw error text only goes into "details".
- Dev / dispatch sessions default to dry-run; open spots are read from the public PerfectMind page without logging in.
