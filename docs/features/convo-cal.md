+++
id = "convo-cal"
title = "Schedule changes in conversations -> keep the family calendar in sync"
summary = "Every 10 minutes on server, read whole Gmail threads / Klasso conversations; a reasoning-tier model lists cancellations / reschedules / make-up lessons; a code gate checks the counterpart announced it or both sides agreed before the executor edits the family calendar and notifies the course / school group; still-under-discussion items are not written."
expert = "gideon-calendar"
paths = ["services/convo_cal/**", "config/convo_cal.toml"]
design = ["docs/design/convo-cal.md", "docs/design/gmail-self.md"]
tests = ["services/convo_cal/test_core.py", "services/convo_cal/test_watch.py"]
+++
- "Is it settled?" is decided only by code `core.gate` (sender / ordering / quoted text / month-day / clock time present in the source); never switch to trusting the model's status.
- Targets are searched only among events with registered keywords and edited only if unique; never touch `gideon-schoolday-*`; occurrences map recurrence_id to local time.
- request_id is derived only from event identity; failed -> `-rN`, reported on the 3rd try, then no more writes; unknown is never re-run.
- New lessons check same-day overlap themselves (with `force_new`, since the capability's +/-1 day fuzzy-name duplicate check would hit the regular lesson the next day).
- Changes are persisted to the thread `note` before notifying; pending-only sends nothing; past dates / `not_ours` are silent; dev sessions default to dry-run.
- Klasso senders are identified only by person id (`klasso.self_ids`), never by display name; cancel / move read the whole editable window to find the originally scheduled occurrence (a moved instance keeps its original-date recurrence_id).
