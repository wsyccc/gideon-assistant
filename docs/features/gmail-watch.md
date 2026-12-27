+++
id = "gmail-watch"
title = "Gmail watcher: new mail → summary push + calendar and schedule confirmation cards"
summary = "Every 10 minutes the server checks new mail over read-only IMAP, filters ads and routes summaries. Reschedules are compared with the iCloud family calendar and confirmed by Alex via an Elsa DM."
expert = "gideon-dev"
paths = ["services/gmail_watch/**", "config/gmail_watch.toml", "config/proper_nouns.toml", "src/gideon/proper_nouns.py", "src/gideon/actionlinks.py"]
design = ["docs/design/gmail-watch.md", "docs/design/gmail-watch-flow.md", "docs/design/gmail-child-routing.md", "docs/design/gmail-self.md", "docs/design/notify-links.md", "docs/design/gmail-caldiff.md", "docs/design/gmail-caldiff-flow.md", "docs/design/caldiff-own-cal.md"]
tests = ["services/gmail_watch/test_watch.py", "services/gmail_watch/test_datecheck.py", "services/gmail_watch/test_quiet.py", "services/gmail_watch/test_invest.py", "services/gmail_watch/test_klasso_dedupe.py", "services/gmail_watch/test_caldiff.py", "services/gmail_watch/test_caldiff_flow.py", "services/gmail_watch/test_caldiff_cards.py", "services/gmail_watch/test_entry_replay.py", "services/gmail_watch/test_flow.py"]
+++
- Read-only IMAP (readonly + BODY.PEEK), ⛔ STORE / delete / move; password via the secret table; sending is `gmail-reply`.
- Dedup by Message-ID + UID; first run sets a baseline; UIDVALIDITY change → date backfill; login rejection reported once, alert after 2 unreadable runs.
- Senders in `config/gmail_watch.toml` are always pushed; child routing / self-sent / calendar lookup / links: design docs; skip what Klasso covered, push after a timeout.
- Model via the standard chain (unavailable = no push, UID not advanced; web uses only the sender domain); `datecheck.py` checks dates against the source; trades: `invest-trades`.
- Creating events from a summary needs child-related, high confidence, date in window. Schedule comparison graph and card threads: `gmail-caldiff-flow.md`.
- One run / one mail / waiting for Klasso are three LangGraph graphs (`gmail_flow.py`, `gmail-watch-flow.md`); every pushed mail goes through the entry graph (teacher mail has a conversation-calendar branch; a dup still sends the DM and card); Klasso notification mail is checked per message against processing records and claimed atomically before a fallback push (`msg-entry`).
