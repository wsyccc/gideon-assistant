# Notification Feishu exit

> `deliver` is a thin shell over the graph `notifydeliver.DeliverFlow`, owner_push is `notifyflow.PushFlow` (`notify-flow.md`). An unknown send result still does urgent / notify_ctx / the Bark copy (if the first message was delivered), then reports unknown.

- `[channel].mode`: `bark` / `feishu` master switch; a category may override with `channel` (klasso / exs pinned to `feishu`). **Feishu exit** (`notifyfeishu.py`): two bots, `[bot.system]` "Gideon System" (Alex only) / `[bot.elsa]` (child messages; categories with `notify_sam` must use it). open_ids are per app (elsa: actors.toml; system: `[bot.system].alex_open_id`, empty = refuse to send). `feishu_to=dm` DMs, urgent also calls the urgent API (failure only recorded `urgent=failed:…`); `group` opens a thread per `thread` in `group_chat_id` (root id in `notify_threads.json`, later reply_in_thread); no group → DM Alex with `fallback=dm`. `also_bark` also sends via Bark (its failure doesn't affect a delivered Feishu message).
- Structured context: the header is "source expert / category / service / evidence" (caller passes `service` / `evidence`), also stored per message id in `<state dir>/feishu/notify_ctx.json`; a reply in the thread reads the whole thread. `images` (JSON `[[local path, caption]]`) are uploaded once; `to=alex|sam` sends to one only; `mail` (filtered by `parse_mail`) goes to `notify_ctx.mail`.
- Failure semantics: failure before sending (no key / no open_id) = BeforeEffect (`bark_fallback=true` categories fall back to plain-text Bark; Bark counts as failed only on 4xx (except 408) / bark-server rejecting it, anything else (no response, 5xx, 408) = unknown); an error during sending = unknown, with the list of delivered recipients, ⛔ no rerun, no Bark fallback (exception: `owner-dm-bark.md`). The connector (`connectors/feishu.py`) marks `api` only for Feishu codes that are definite rejections (`LARK_DEFINITE_CODES`: params / permission / target / content / rate limit / token), the only case where format degradation is allowed; other codes, non-JSON HTTP errors (-1) and proxy 502 = unknown.
- Dedicated groups: a category with `chat_id` sends straight into that group (no thread root or DM, `to` ignored), read back with `get_message_raw` (`readback`; `verify_push` accepts only ok). Not combinable with notify_sam / also_bark / bark_fallback (cannot send = failed, resent next round). exs / klasso / gmail.child / school → the "EXS" group (non-child gmail and klasso.ops only to Alex); gmail.course → the course-notices group (Elsa is a member).
- Long bodies: if one message cannot hold it, split; the first part goes via the normal route marked "not finished", and the rest continue in the thread under each recipient's message; delivery records `parts` / `parts_readback`, verify accepts only all-ok (`lark-long.md`).
- Alex-DM-only categories (`notifycat.ALEX_DM_ONLY`, currently `face.enroll`: enrollment collages contain other children's faces): validated at load + re-checked in `deliver` against the same config before sending; pushes whose evidence starts with `face-enroll:` are checked whatever category they claim.
- klasso / exs are merged in: `klasso_watch.feishu_push` / `exs_watch.feishu_push_all` are thin wrappers over `notifyclient.push(category=klasso|exs, …)` and no longer talk to Feishu themselves.

## Bot split and union_id
**Bot split**: every category sets `kind`: `life` must use `bot = "elsa"`, `system` (security / software / faults) `bot = "system"`; `notifycat.load` rejects mismatches.

The system bot prefers `[bot.system].alex_union_id` for Alex (shared across bots under the same developer); send uses receive_id_type=union_id, urgent uses user_id_type=union_id; only if empty fall back to alex_open_id.

**Switched over**: production `[channel].mode = "feishu"`. `tests/conftest.py` pins the default `notifycat.load()` to bark; `test_production_table_mode_is_feishu` locks the production value.

## System bot replies use level=high

Normal replies in system threads: `bot._handle` first lets the gateway draft as before (read-only capabilities may gather evidence); when there is no pending write, `sysbot.review_reply` hands the draft to `agents.high.run_high`
(Qwen xhigh rewrite → Codex → agy → Claude review; see "level=high" in `docs/design/agents.md`), **replying only after review passes**, with a confirm / cancel button card (`ask-buttons.md`; promises in the text asking him to type are removed or replaced by `gideon.askwords`);
if it fails (no convergence / reviewer unavailable) only the disagreement is reported and no executable plan is left (`plans.json` records `unapproved`); family / child content is reviewed too.
When Alex confirms (typing 「做 / 可以」 (do it / OK) also counts, questions don't) → code creates a feature backlog item from the reviewed plan and auto-dispatches gideon-dev (deduped by "plan thread <root>");
writes still go through ConfirmGate / the executor; the bot never executes them itself. Tests: the level=high cases at the end of `test_sysbot.py`.

- Categories may set `evidence_paths`: stored with `notify_ctx.json`, and system-thread diagnosis reads only those evidence files; see `sysbot-diagnosis.md`.
- Per-push evidence screenshots `evidence_files`: only images inside the category's evidence dirs, copied to a read-only snapshot (`feishu/evshots/`) before sending; snapshot paths are appended to `evidence_paths` and sha256 stored in `evidence_sha`; uncopyable files are skipped without blocking the notification. Image rules: `sysbot-agent-evidence.md`.

- Rewrite prompt `REWRITE_PROMPT`: the model must say where it is stuck and the most likely cause; ⛔ never ask Alex for material (e.g. "send me the alert text"); if the original reply has the answer, keep it rather than turning it into "not yet investigated". Rewritten system-thread replies pass the investigation-chain output gate once more (`sysbot-agent.md`).

Plain-language gate fallback: rewrite escalates Qwen → Codex → agy → Claude (on friday with gifted API credit a direct-call tier comes first, `openai-api.md`); all fail → code template; ⛔ never a "not posting yet / ask again" placeholder (`plain-reply.md`). Three-part form is for alert pushes only; chat replies go through `plainout.answer_gate` (`fallback` used when a template fails fact checks; `keep_nofault` keeps "not a fault" for the system bot). With `unverified` (deals answers), text failing its `check` → the code answer that passes, else that sentence, ⛔ never unverified text.

- `klasso` param: `parse_klasso` accepts only `conv.…` conversation ids, `person.<uuid>` teacher ids and teacher names, stored under `klasso` in notify_ctx; Klasso replies to the teacher from the thread pin the conversation with it (`docs/design/klasso-reply.md`). Bad format = not stored, the notification still goes out.

- Links: the plain-language gate lets clickable URLs through (reviewer / codex inside a URL do not count as internal process); rewrites ⛔ may not add / alter URLs, and URLs lost by a rewrite or template are appended as a final "链接: …" (links) line (`plain-reply.md`). Category `gmail.private` (`feishu_to=dm`) carries links from school / course mail that are personal to Alex (`notify-links.md`).

- `verbatim` (send as is) categories: see `owner-dm.md`.
- `reply_to`: for DM categories Alex's copy replies in the thread where they asked, falling back to a DM if rejected; `reply-to-thread.md`.

Connector `Feishu` (moved from `feishu-bot.md`): adds `urgent()`, `id_type` for `send_text/send_post` (group chat_id), and `load_secret(name)` can read another bot's key (used by the notification exit).

The criterion for promises asking him to type is in `askwords.py`: third-party steps and draft quotes are not removed, see `ask-buttons.md`.
