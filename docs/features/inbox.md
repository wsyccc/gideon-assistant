+++
id = "inbox"
title = "Secretary: pluggable source layer + unified message table"
summary = "Source plugins (Gmail / Hotmail / Elsa and system bot chats / Klasso …) are registered in config/inbox.toml; server cron inbox-sync pulls into NAS gideon.inbox_msg: redacted copy + source ref, idempotent on source+ext_id, owner identified by account, archived_at set after retention."
expert = "gideon-dev"
paths = ["src/gideon/inbox/**", "services/inbox_sync/**", "config/inbox.toml", "src/gideon/dev/backlog_sql/0030_inbox_msg.sql"]
design = ["docs/design/inbox.md", "docs/design/inbox-sources/INDEX.md"]
tests = ["tests/test_inbox.py", "tests/test_inbox_sources.py"]
+++
- The plugin contract lives only in `inbox/core.py`: module constants `MODES` / `CAN_REPLY` / `REPLY_VIA` + `poll(src, state, ctx) -> Batch`; config validation `core.validate` (plugin exists, mode / reply channel match its declaration, secrets present, runs_on registered, account resolves to an owner).
- New source = `inbox/sources/<plugin>.py` + `docs/design/inbox-sources/<plugin>.md` + an INDEX line + an entry in `config/inbox.toml`; ⛔ don't change the core. Test lock: every registered source has a plugin md listed in INDEX.
- Identity: owner = `identity.account_actor(source account)`; senders by address / principal (`identity.mail_actor`), signature only goes into sender; direction = out ⇔ sender = owner.
- Table `gideon.inbox_msg` (migration 0030): write = `INSERT … ON CONFLICT (source, ext_id) DO NOTHING` + read-back by ext_id; no read-back = `UnknownWrite`, watermark not advanced (rerun is idempotent).
- Existing services (gmail-watch / deals-watch / feishu_bot / klasso-watch) are unchanged: plugins read their stored data (Gmail reuses imapfetch read-only).
