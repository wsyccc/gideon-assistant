# Butler capability-gap self-learning

Motivating case: a family member asked the bot to look at her profile picture and Gideon had no tool for it. The loop: can't answer -> record
the gap -> an agent drafts a capability proposal and DMs Alex -> Alex presses 「确认执行」 (confirm and run) -> code creates a backlog item and auto-dispatches it ->
once deployed, the bot replies "done" in the same thread. Graph: `capability-gap-flow.md`.

## Who decides what (code vs model)

- **Detecting gaps = code.** `gateway.agent.handle(gap_reporter=…)` gives the model a `report_capability_gap(question, missing)` tool; two code
  paths backstop it: the model calls a non-existent tool, or the reply contains the fixed phrase 「这个我还不会」 (I can't do this yet) without calling the tool -> code
  records it. The stored **original words come from the Feishu event body**, never a model paraphrase.
- **Recording and dedupe = `feishu_bot/gaps.py`**: `<state dir>/feishu/gaps.json` (flock transactions; both the bot and gapwatch write it).
  Similar gaps (normalized text + bigram Jaccard >= 0.6) merge into an existing one; at most 10 new gaps per day; gaps Alex rejected are not
  raised again for 30 days.
- **Proposal = model** (`gapwatch.make_plan`, registered as `capability-gap-plan`): runner default Qwen -> Codex -> agy -> Claude (family content not
  special-cased). The model sees recently completed backlog items; if it identifies an existing fix (`already_done`) and code confirms that item
  is really done -> no proposal; the system bot tells Alex where it already exists (marked covered). Output is checked by `parse_plan` (capability
  id shape, not already existing, expert registered); busy / invalid model -> queued retry (`PLAN_WAIT`=30 minutes, no empty template), and only
  after timeout a code-built short template saying "full proposal to follow" and "not model-evaluated".
- **DM = code**: at most 3 proposals per day, sent to Alex as a button card by the "Gideon system" bot (`alex_target`, union_id; not Elsa), plus
  a reply in the source thread (the question in Elsa) saying the proposal was DMed; approval replies also work in the system-bot thread (bot.py
  uses the shared state dir); includes the original question, asker and repeat count; the read-back `message_id` becomes the thread id; no
  read-back -> `unknown`, no resend.
- **Approval = code, Alex only**: the card button, or a confirmation word from actor=alex in the proposal thread (root = proposal message; same table
  `gaps.PROPOSAL_YES`; if not taken, `why_not_taken` says why) -> `filing.file(kind=feature, auto=True, expert=gideon-dev)` (duplicate check first, `backlog-dedup.md`) with the gap id in notes (re-delivery creates no second item) -> thread
  reply "scheduled bl-xxx". Explicit rejection -> `dropped`. Sam's replies don't count (they can't reach Alex's DM; code re-checks the actor).
  New capability code is implemented by gideon-dev (same as intake); the owning expert from the proposal goes into acceptance and notes.
- **Follow-up = `gapwatch.progress`** (server cron every 10 minutes): reads the backlog item back; `done` and the new capability is `enabled` in the
  server registry (after autosync pulls and pm2 restarts) -> thread reply "done" + evidence summary, and a reply to the asker's original message
  that they can ask again; `done` but not enabled within 6 hours -> one honest "not live yet"; `blocked` -> the blocker text in the thread (once
  per blocker); item dropped -> explained.

## Check the capability catalog before declaring a gap

Counterexample: a gap asked Alex for EXS portal credentials although `exs.portal.*` was already in the Synology secret table. All logic is in
code (`gateway/capcatalog.py`, data sources in `config/datasources.toml`):

- Every Qwen call gets the capability catalog merged in by code (capabilities / monitor services / data sources / stored credential names), not by prompt.
- `agent.handle` `report`: a gap asking for stored credentials -> always rejected; a data-source keyword hit when no existing tool was tried this turn -> rejected and sent back to look first (no gap recorded).
- `gapwatch.propose`: gap text or model proposal asking for stored credentials -> marked `covered` (`covered_by` records the data source), no DM to Alex.
- Replay test `test_replay_2026_10_28_concert_question_…`: the old behaviour (recording the gap directly) -> red.

## Not done / boundaries

- New capabilities still go through registration / executor / write confirmation; this flow only proposes, approves and tracks progress.
- In dev sessions (dispatch env present) gapwatch defaults to dry-run; `--real` sends for real.
- With no model available gaps just accumulate in `new`, never lost; a full daily cap carries over to the next day.
- When Sam asks, Elsa has no `knowledge_search` (owner only), so "look first" rejection only applies when read-only tools exist.

## Build vs. buy

- A: build it (this design) on the existing feishu-bot / backlog DB / unified runner / dispatch queue, ~300 lines of glue; no new dependencies, licenses or external surface.
- B: an open-source agent self-learning / skill-library framework. They assume the agent writes and runs new tools itself, conflicting with Gideon's boundary (new capabilities must be registered, go through the executor, be verified on hardware and approved by the owner); they would add a second tool registry. Not chosen.
- C: prompt the model to ask for help: breaks `workflow.code-over-prose`. No.
Conclusion: build (A) -- it reuses existing infrastructure and keeps approval and item creation in code; frameworks conflict with the safety boundary.

## Source of truth and periodic review

- Gaps: `feishu/gaps.json` in the server state dir (read/written only by the server bot and the gap-watch cron); backlog: gideon DB on the Synology (`Backlog`); whether a capability is live: the registry in the server checkout.
- Review: `gap-watch` is registered in `config/services.toml` (server, every 10 minutes), drift via `bin/gideon-dev deploy check`, max_silence 1h.

## How changing facts are derived

- Thread ids aren't derived: the proposal's `message_id` is the root and reply events' `root_id` must match it (`bot.thread_key`).
- "Deployed" isn't derived from time: the capability must have `status == "enabled"` in the server registry; only after 6 hours without that is "not live yet" reported.
- Daily caps count by UTC calendar day.

## Agent fallback

The model only drafts proposals (`capability-gap-plan`): Qwen -> Codex -> agy -> Claude; invalid output is retried for 30 minutes, then the short template states it wasn't model-evaluated; recording gaps and approval never depend on the model.

## What will change / what to do on errors

- Gaps from people other than Sam are recorded the same way; if Alex's open_id changes, update `config/actors.toml`.
- No reply in an approval thread: the gap stays `proposed` without expiry.
- Proposal send outcome unclear (no message_id) -> `unknown`; check `feishu/gaps.json` by hand, ⛔ no automatic resend.
- Item creation fails -> said honestly in the thread; the gap stays `proposed` and Alex replying again retries (deduped by gap id).
- Feishu bot code swaps (inflight markers, orphan replay, `deploy restart-idle feishu-bot`): see `docs/dev/placement.md`.

## Classifying replies in proposal threads

`gaps.classify_reply`: explicit refusal words (不做 / 先别 / 算了… = no / not yet / forget it) = dropped; starting with a confirmation word = approve, with any extra text stored in the item notes (`owner_note`); anything else (e.g. "what does this mean") = a question, not dropped, no cooldown. Replies are `raw=True`, bypassing the plain-language rewrite so the gap id and real state are kept. A similar code-first handling of thread replies is face corrections / naming in Klasso face-guess threads (`gideon.face.feedback.handle_reply`, after gap replies), see `docs/design/face-id.md`.
