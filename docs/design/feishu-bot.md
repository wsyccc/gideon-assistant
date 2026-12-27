# Lark international bot: two-way interaction with Gideon by replying in threads (domain open.larksuite.com)

A long-lived connection on server: Alex replies in a notification thread, Gideon reads the context, continues the work and replies in the same thread.

## Existing options (`workflow.reuse-before-build`)

- Candidates: official SDK, lark-cli (credentials belong to the dev harness), HTTP callbacks (need public ingress), Bark (one-way).
- Decision: the MIT `lark-oapi` SDK for events (auto-reconnect, outbound only, secrets in memory); sending / reading via REST wrappers in `connectors/feishu.py`.

## Source of truth and periodic checks

- Identity source of truth = `config/actors.toml`: `[[principal]] kind="feishu" id="<open_id>" actor="alex"`. **Unregistered open_ids never reach the model**;
  they are only logged to `<state dir>/feishu/unknown_senders.jsonl` (Alex sends the bot one message once to obtain their open_id there, then writes it into actors.toml).
- App credential source of truth = the NAS secret table `lark.gideon.app_secret` (App ID `cli_example02` lives in `connectors/feishu.py`, not secret).
  The long-lived process reads it into memory via `secretstore` at startup; ⛔ never written to disk, argv or logs.
- Thread context source of truth = the Feishu thread itself (`im/v1/messages?container_id_type=thread`, latest 40 in reverse chronological order then reversed, so long threads never lose the newest; links are fetched too); no local history. Only "pending operations" and "processed message_ids"
  are stored in `<state dir>/feishu/{pending,seen}.json`.
- Long-lived service: `feishu-bot` in `config/services.toml` (server, pm2, ecosystem template `services/feishu_bot/ecosystem.config.cjs`
  copied to `~/services/feishu_bot/`). Entry `listener.py`: on `im.message.receive_v1` it immediately enqueues (Feishu requires an answer within 3 seconds); serial vs parallel: `msg-queue.md`.
- Sending: `services/feishu_bot/send.py --to alex --title … --body … [--source expert]`, recipients resolved from actors.toml;
  dev sessions default to dry-run (only `--real` sends); the returned `message_id` serves as readback — none → unknown outcome, no rerun.
- Recipients by category (source of truth `config/notify.toml`): system messages go only to Alex; child messages (Klasso / EXS / course mail) go to Alex + Sam, with a decision on whether to write to the family travel calendar.
- Watch-type pushes send only new items (stable per-item key); seen / sent items ⛔ never go to the model or get pushed again.

## Deriving changing facts

- Thread id: the event's `thread_id`, else `root_id`, else this message's `message_id` (replying with `reply_in_thread=true` opens a thread).
- tenant_access_token expires in 2 hours: cached in memory and refreshed 5 minutes before expiry; on 99991663/99991668 refresh and retry once.
- Pending cards, their lifetime and button wiring: `card-click.md`. Write-capability state and whether params are valid are
  always checked by the executor at that moment.

## Agent fallback

Alex's text and image posts go to `modelturn` first. Thread root, recent messages, notifications, previews and confirmation state are reference material only; plaintext credentials are masked first.
Selling-preview thread routing: `idle-chat-sell.md`.
Ordinary Q&A uses registered capabilities. Writes verify the original wording, that the reply targets the latest version, identity, params, host and idempotency key, and report results from readback.

Former keyword entry points (`sell.classify`, `_idle_revise`, `is_confirm/is_cancel`, `gaps.classify_reply`, `face.feedback.handle_reply`, `coordbot` verbs, `sysbot.is_fix/is_do`, `elsainv.wants`, `mailreply.intent`) are now actions the model may choose: selling-listing steps, draft edits, confirm / cancel, gap approval, face labels, coordinator plans, system fixes, mail-reply drafts.

Routing uses the runner's Qwen medium → Codex → agy → Claude, interactive first, 35-second task budget per tier. Account rotation and later tool time are counted separately.
Cloud work carrying the original mail (drafting, deepanswer) sets `no_search` and skips agy.
React with an emoji (OnIt) on receipt, ⛔ no extra "收到…" ("got it…") text; chat replies use the answer exit `exit_text` (⛔ no three-section format / collapsing; `answer-card.md`).
If all three tiers are unavailable, use the original simplified path and note "这次是简化处理" ("simplified this time") in the reply. Image-only messages are filed as usual; card buttons are verified and executed directly.
Read-only investigations still need separate authorization to create backlog items when degraded. Coexisting confirmation objects must each be answered separately. Plans and backlog items count only when read back from the source of truth; the outbox doesn't count.
Auto-dispatch can act by backlog id. Ordinals refer to the latest delivered list; saying it directly in the thread also works.
Confirmations without a reply target (parent = root in a thread also counts) only accept versions delivered before receipt, and new versions clear old delivery ids; an action that can't proceed falls back to chat / a plan: `feishu-confirm-binding.md`.

## What may change / failure handling

- Developer console (browser): once the client is connected, under "Events & Callbacks" choose **long connection**, subscribe to
  `im.message.receive_v1` (with scope `im:message.p2p_msg:readonly` enabled), then "create version and publish". Without this no messages arrive.
- Adding Sam: have her message the bot once → read `unknown_senders.jsonl` → add a principal in actors.toml.

## Entity lookup and timeouts

The model may not guess entity_ids: `ha.find_entities` first; room temperature = `home.overview` `indoor_temperature` (climate readings only). Feishu-path Qwen budget `budget_s=600`.

## Capability-gap self-learning

Unanswerable questions are recorded as gaps → proposal DM'd to Alex → only when they tap "确认执行" (confirm) on the plan card is a backlog item created → the result is reported back in the thread. Design: `capability-gap.md`.


## Replies to the "Gideon System" bot

In threads of system notifications (`notify.owner_push` sent via `bot.system`), Alex can reply directly:

- **Two apps, one pm2 entry**: `listener.py` without args handles elsa and spawns a `--bot system` child (the lark ws event loop is module-global, so one process cannot run two Clients). system state lives in `feishu/system/`.
- **Alex only**: system-app senders are identified by `union_id`, registered as `kind="feishu_system"` (open_id differs per app; kept apart from elsa's `feishu`) in `config/actors.toml`; unregistered → only `unknown_senders.jsonl`.
- **Diagnosis with notification context**: evidence is looked up in `notify_ctx.json` by thread root. Write capabilities are confirmed via `ConfirmGate` and executed as `feishu_system`.
- Thread conversation: Qwen → output gate → Codex → agy → Claude read-only investigation (device hints `lanhint`; code search uses only ports + allowlisted proper names; replies without evidence are labeled "按话题推断" ("inferred from the thread")); actions go through Qwen + write confirmation: `sysbot-agent.md`.
- Fix dispatch: `sysbot-agent.md`, evidence `sysbot-agent-evidence.md`
- Fix sessions: fix-session.md (also called by the dispatcher); graphs `sysbot-fix-flow.md`, `elsa-investigate-flow.md`
- **Reporting results**: `gap-watch` (every 5 minutes) also runs `sysbot.progress`: backlog done → evidence summary in the original thread; blocked → the blocker (each blocker said once); dropped → explanation.
- Console steps: same as for Elsa, on the "Gideon System" app; grant `im:message.p2p_msg:readonly`, publish a version.
  The client must be connected before the long-connection setting can be saved.

Plain-language gate (three sections ≤8 lines, review not exposed): `plain-reply.md`.

When Alex / Sam / grandma is dissatisfied → the hook only files a ticket, by send time: `doctor.md`.

Idle-item drafts and multi-action publishing: `idle-listing.md`, `idle-chat-sell.md`.

Answer completely before replying / follow-ups on the original mail / usage cards: `answer-effort.md`, `answer-effort-mail.md`, `usage-cards.md`,
`read-loop-flow.md`. Follow-up dedup: `deals-followup.md`.
