+++
id = "gmail-watch"
title = "Gmail watcher: new mail → ad / needs action → model summary (standard chain) → push (school to EXS group) + calendar"
summary = "Every 10 minutes the server reads new mail for alex@example.com over IMAP (app password, readonly); the model classifies ad / action / info and summarizes; ads are not pushed. Child-related: school → EXS group, extracurricular → courses group, unclassifiable → Alex only, plus a calendar decision; everything else → Alex only."
expert = "gideon-dev"
paths = ["services/gmail_watch/**", "config/gmail_watch.toml", "config/proper_nouns.toml", "src/gideon/proper_nouns.py", "src/gideon/actionlinks.py"]
design = ["docs/design/gmail-watch.md", "docs/design/gmail-child-routing.md", "docs/design/gmail-self.md", "docs/design/notify-links.md"]
tests = ["services/gmail_watch/test_watch.py", "services/gmail_watch/test_datecheck.py", "services/gmail_watch/test_quiet.py", "services/gmail_watch/test_invest.py", "services/gmail_watch/test_klasso_dedupe.py"]
+++
- Read-only IMAP (readonly + BODY.PEEK), ⛔ no STORE / delete / move; the password reaches memory only via the secret table; sending is `gmail-reply`.
- Dedup by Message-ID + UID; first run sets a baseline; UIDVALIDITY change → date-based backfill.
- Lists in `config/gmail_watch.toml`; listed senders are always pushed; child routing in the design doc.
- Klasso notification mail: not pushed if klasso-watch already covered it; pushed as a fallback after a timeout.
- Model via the standard chain; unavailable = no push, UID not advanced, retry next run; web lookups of an org use only the sender domain.
- Calendar: written via `calendar.create_event` only if child-related + high + valid fields + in window (unknown is never retried); otherwise a suggestion.
- Login rejected → one reminder; alert only after 2 consecutive unreadable runs.
- Date check `datecheck.py`: summary dates must be found in the source with the source's year, else re-ask once, then block.
- Trade recording: see the invest-trades card; pushes carry the source mail's `mail_meta`.
- Self-sent mail is not pushed; read the calendar before suggesting; the "from" line uses only the From header (`gmail-self.md`).
- Links: `notify-links.md`.
