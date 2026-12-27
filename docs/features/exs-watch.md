+++
id = "exs-watch"
title = "EXS parent portal (MySchool) announcement watcher: full text + attachments -> Qwen-first summary -> \"EXS\" group"
summary = "Runs on server once a day at 10:00 local (cron 0 17,18 UTC; code lets only the 10:00-local run through). Via ssh tunnel + CDP it opens its own tab, logs in (exs_portal.session) and issues read-only POST /graphql from inside the exs.schoolportal.example tab of the dedicated ego instance on friday. New announcements (deduped by id): body + PDF text + images go to the model for a summary, posted to the \"EXS\" family group; the calendar only gets family days."
expert = "gideon-calendar"
paths = ["services/exs_watch/**", "services/exs_portal/**"]
design = ["docs/design/exs-watch.md", "docs/design/exs-watch-flow.md"]
tests = ["services/exs_watch/test_watch.py", "services/exs_watch/test_flow.py"]
+++
- Reuses `services/klasso_watch` (cdp / state I/O / retries / image-caption checks). ⛔ Never reads cookies, never clicks submit / sign-up / pay; sends only read-only `query` operations (asserted in code).
- Tabs: only its own, via `cdp.owned_tab`, always closed. ⛔ Never reuses someone else's tab.
- Dedupe by announcement id; first run only records a baseline. State `~/.local/state/gideon/exs/seen.json`; key `exs-<id>:group` (posted to the "EXS" group); if not delivered, retried next run.
- Summaries go through `run_agent` default chain Qwen -> Codex -> Claude. Whole chain unavailable = no raw text pushed, not marked seen, retried next run.
- Attachments: only PDFs (text via pypdf) and images from allow-listed domains; each image uploaded once, image_key reused.
- Login failure / fetch failure alert only after 2 consecutive runs (category `klasso.ops`, owner only), once per day per kind. Calendar writes only family days (`school-family-day` card). Dev sessions default to dry-run; `--real` actually sends.
- Single login entry point `services/exs_portal/session.py` (`login` / `ensure_logged_in`): every other portal feature reuses it, ⛔ no second login implementation. Credentials reach memory only via secretstore. Success = dashboard reached + graphql total>0.
- One round = graph `ExsFlow`, pushed through the entry graph; identical text from Klasso is pushed once.
- Once a day at 10:00 local: cron `0 17,18 * * *` (UTC); `should_run` lets only the 10:00-local run through, the other exits 0 (`--force` for acceptance runs).
