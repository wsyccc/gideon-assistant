# Inbox secretary · source plugin index

> Overview `docs/design/inbox.md`; registry `config/inbox.toml`; contract `src/gideon/inbox/core.py`. One md per plugin (avoids an oversized page).
> New source: write `src/gideon/inbox/sources/<plugin>.py` + `<plugin>.md` here + one row below + one entry in `config/inbox.toml`.
> `tests/test_inbox.py::test_real_config_validates_and_every_source_has_plugin_doc` locks: every registered source is in the table, every plugin has an md.

| Source id | Plugin | Fetch | Read-only / reply | Reply channel | Account → owner | runs_on |
| --- | --- | --- | --- | --- | --- | --- |
| `gmail-alex` | [gmail.md](gmail.md) | poll (IMAP All Mail) | can reply | gmail.send_reply | email:alex@example.com → alex | server |
| `hotmail-alt` | [hotmail.md](hotmail.md) | poll (deals saved-mail files) | read-only | — | email:alex.alt@example.com → alex (signed Sam Lee but still Alex) | server |
| `elsa-chat` | [lark_chat.md](lark_chat.md) | poll (convo_turn bot=elsa) | read-only | — | lark_bot:elsa → alex | server |
| `system-chat` | [lark_chat.md](lark_chat.md) | poll (convo_turn bot=system) | read-only | — | lark_bot:system → alex | server |
| `klasso` | [klasso.md](klasso.md) | poll (session spool) | can reply | school.klasso_reply | klasso:friday-ego → alex | server |

Redaction rules are all `secrets` + `cards` (`src/gideon/inbox/scrub.py`). "Can reply" = the reply channel is a registered capability (draft shown to Alex first, sent only after he confirms, read back);
the unified table and the plugins themselves are read-only.

Later (separate items): Discord / Telegram (push: bot receives and calls `inbox.sync.feed`), other mailboxes (reuse the gmail / hotmail plugins, config only), WeChat DMs (widen the iPad read scope).
