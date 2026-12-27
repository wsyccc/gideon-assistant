+++
id = "notify-hub"
title = "Notification hub: category table and unified client"
summary = "Pushes to Alex have exactly one exit, notify.owner_push; callers report only a category, level / destination come from config/notify.toml; a code gate forbids scattered Bark clients."
expert = "gideon-dev"
paths = ["src/gideon/notify*.py", "tests/test_notify_gate.py", "src/gideon/plainout.py", "src/gideon/askwords.py"]
design = ["docs/features/connector-ha.md", "docs/design/notify-feishu.md", "docs/design/notify-flow.md"]
tests = ["tests/test_notifyclient.py", "tests/test_notify_gate.py", "tests/test_notifyfeishu.py", "tests/test_notifyflow.py"]
+++
- Category table `config/notify.toml`: `urgent` (urgent DM + Bark at the same time), `daily` (the "Gideon" group, one thread per expert), `ops` (the "ops" thread in the group). Each category has `expert`, `feishu_to`/`thread`, `also_bark`, `notify_sam`, `evidence_paths`.
- `[channel].mode` is the bark / feishu master switch; a category may override with `channel` (klasso / exs are pinned to feishu). Feishu exit `notifyfeishu.py`: two bots (system "Gideon 系统" (Gideon system) sends only to Alex; elsa sends to Alex + Sam), DM / group thread / dedicated group chat_id (exs / klasso / gmail.child / gmail.course / school) / urgent / structured header / failure semantics — all in `docs/design/notify-feishu.md`. klasso / exs are merged in (thin wrapper `notifyclient.push`).
- Client `notifyclient.py`: `push` (in-process Executor), `push_cli` (subprocess running `bin/gideon run`, for scripts like quota exporters / check-in / telegram_hezu); never raises; friday forwards to the server over ssh. netsec has its own 6-hour reminder cadence and passes `force=true` (logged) to bypass the 24h same-text dedup.
- Per-service Bark clients have been removed; `test_notify_gate.py` fails on `BARK_*` / `api.day.app` / `bark_push` / `notify.send(` anywhere except `node/bark_push.py` / `connectors/notify.py` / `services/bark_server/`, and on executor calls without a category.
- The first block of a post body does not repeat the 【title】 (`with_title=False`); plain text keeps it.
- Not done: moving the Bark key into the secret store. Already switched to `mode=feishu`.
- The notification body (scrubbed, cut to 1500 chars) and evidence paths are recorded in `notify_ctx`; the thread prompt includes the body.
- Category cards: `deliver` first sends each recipient the `lark_cards.card_for` card (images converted to image_key inside the card), falling back to the original text / image post only on API rejection; see `docs/features/lark-render.md`.
- Family-class (Elsa bot) pushes use `gate(family=True)` to block "not a problem / not a fault" messages.
- The plain-language gate also blocks underscore codenames / hashes / relative paths; bodies are run through `plainout.scrub` first (`plain-reply.md`); rewrites may not add conclusions.
- Typed promises: `ask-buttons.md`.
