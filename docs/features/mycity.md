+++
id = "mycity"
title = "MyCity community-course watcher: scripted login -> registered courses into the family calendar / change alerts / new registrations / open-spot alerts"
summary = "Several times a day on server, log in to City of Example City by script (username -> password from secrets table -> Hotmail verification code), read \"My courses\" and diff by course number against the snapshot: write to the family calendar, tell Alex about changes via Elsa; alert when a subscribed full course has an open spot; once a code is accepted, move only that one mail to Trash."
expert = "gideon-calendar"
paths = ["services/mycity/**"]
design = ["docs/design/mycity.md", "docs/design/mycity-calendar.md"]
tests = ["services/mycity/test_login.py", "services/mycity/test_otpmail.py", "services/mycity/test_courses.py", "services/mycity/test_spots.py", "services/mycity/test_watch.py"]
+++
- Login only talks to login / api.city.example; tokenId / verification code stay in memory, logout after use; each input is submitted once; a rejected password stops logins keyed on the pre-login sha.
- Verification mail: recognised only if the subject explicitly says it is a code; only after it is accepted is it UID MOVEd to \Trash and read back, never EXPUNGE / touch other mail; refresh token is read-only.
- Calendar is reconciled against the calendar ledger: when the signature changes, create the next-generation series then delete the old one; follow-up step id = identity + attempt + param hash; record the uid actually created.
- failed -> `-rN`, at most 3 times; unknown / running are never rewritten, reported once; push text passes the plain-language gate, raw error text only goes into "details".
- Dev / dispatch sessions default to dry-run; open spots are read from the public PerfectMind page without logging in.
