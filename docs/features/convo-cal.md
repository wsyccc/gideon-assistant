+++
id = "convo-cal"
title = "Schedule changes in conversations -> keep the family calendar in sync"
summary = "Every 10 minutes on server, read whole Gmail threads / Klasso conversations; a reasoning-tier model lists cancellations / reschedules / make-up lessons; a code gate checks the counterpart announced it or both sides agreed before the executor edits the family calendar and notifies the course / school group; still-under-discussion items are not written."
expert = "gideon-calendar"
paths = ["services/convo_cal/**", "config/convo_cal.toml"]
design = ["docs/design/convo-cal.md", "docs/design/convo-cal-flow.md", "docs/design/convo-replace.md", "docs/design/gmail-self.md", "docs/design/msg-entry-klasso.md"]
tests = ["services/convo_cal/test_core.py", "services/convo_cal/test_watch.py", "services/convo_cal/test_replace.py", "services/convo_cal/test_flow.py"]
+++
- "Is it settled?" is decided only by code `core.gate` (sender / ordering / quoted text / month-day / clock time present in the source); never switch to trusting the model's status.
- Targets are searched only among events with registered keywords and edited only if unique; never touch `gideon-schoolday-*`; occurrences map recurrence_id to local time.
- request_id is derived only from event identity; failed -> `-rN`, reported on the 3rd try, then no more writes; unknown is never re-run.
- A newly booked lesson first goes through subgraph convo-replace (`replace.py`): an existing entry on the same day with the same party / same correspondence (including ones made elsewhere) is a time change → replace (update_event / move_occurrence), recorded only, ⛔ no notice / clash card; ask only if unclear.
- New lessons check same-day overlap themselves (with `force_new`, since the capability's +/-1 day fuzzy-name duplicate check would hit the regular lesson the next day).
- Changes are persisted to the thread `note`, then own_cal, then notified; pending-only sends nothing; past dates / `not_ours` are silent; dev sessions default to dry-run.
- Klasso people are identified only by person id, never display name; cancel / move search two months back plus the whole editable window for the original occurrence.
- Results handed to the entry graph are kept in `handed` until delivered, ⛔ don't clear them elsewhere.
- Notices are composed by the entry graph; new teacher mail / Klasso messages wait for that Gmail / klasso-watch round; written changes go to own_cal; days counts only what was actually handled, not failed writes still retrying (`msg-entry`).
