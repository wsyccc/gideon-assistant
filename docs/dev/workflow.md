# gideon-dev development workflow

## An idea from chat to production

1. **Clarify the need**: restate Alex's idea and list acceptance criteria; ask about anything vague first. Record it in `planning/feature_list.json` (new number PA-xxx).
2. **Check what exists**: `bin/gideon caps --all` for existing capabilities; reusable code in `src/gideon/connectors/`, `src/gideon/node/`; whether the dev harness did something similar (`docs/reference/dev-harness-lookup.md`). Decide the owning expert first (does an expert in `config/experts.toml` own this area?); if not, create one per "Adding an expert" below.
   **Off-the-shelf options**: `bin/gideon catalog search <term>` searches the capability catalog, then HACS / GitHub community projects; evaluate in the order of `rules/workflow/workflow.reuse-before-build.md` (use directly -> fork and extend -> build our own) and write the conclusion into the design's "build vs. buy" section.
   **General expert requirements**: the design states the source of truth and periodic review, how changing facts are derived, the agent fallback, and what will change / what to do on errors (`docs/design/expert-principles.md`).
3. **Register**: add the capability to `config/capabilities.toml` (`status = "proposed"`, `runs_on`, `expert`) and run `bin/gideon-dev gen`.
   In AGENTS.md only the gate table section is replaced (`<!-- gates:start/end -->`, gate list `config/gates.toml`); outside it the file is kept as it is at write time. `gen` reads feature cards once per run (`gen._cards_once`; it used to take 30+ seconds); `gen.agent_files(root)` computes only expert index packs without importing handlers, which dispatch verification uses to recognize whether index packs changed by a domain session are derived files (`docs/design/expert-dev-landcheck.md`).
   Registration errors (missing fields, valid TOML with wrong field types -- checked against dataclass annotations by `config.type_problems`, no bool coercion, array fields must be arrays -- failed validation, unreadable files) always raise ConfigError from `config.load`, and `gen` reports them; when the registry can't be read, hooks block `gideon run` / ssh (`docs/design/hook-gate-errors.md`).
   Code that needs to know "whose mail / account is this" reads `actors.toml [[account]]` (`Registry.accounts`; people only via `config.load_people`, through `core/identity.py`), ⛔ never guesses from display names / forms of address (`docs/design/identity-accounts.md`).
4. **Implement**: first `bin/gideon-dev context --files <files to change…>` to read the required pack (rules + feature cards); for multi-step flows first judge per `docs/design/langgraph-start.md` whether to use a LangGraph graph (prefer it when possible, reuse the common parts first; the experts' dev section `gen.DEV_SECTION` points to the same page); new code files join an existing card's paths or get a new card (`docs/dev/features.md`). Handlers live in `src/gideon/connectors/`; anything needing secrets or target-local resources goes in `src/gideon/node/` and runs over SSH. Write capabilities need a verify. A new `bin/gideon-dev` subcommand that is only a thin wrapper (logic in its own module) gets a dedicated card for that module rather than crowding the `dev-cli` card body (whose read budget is already at the limit).
   **Using LLMs / agents**: only call `gideon.agents.runner.run_agent`, fixed order local Qwen -> Codex (automatic account rotation) -> Claude (rotates on rate limits); ⛔ never start claude / codex directly or configure separate accounts; declare the expected output and tool permissions (no tools by default) and write the fallback for all tiers failing. See `docs/design/agents.md`.
   **Runtime usage card** (rule `capability.usage-card`): add a usage-card section for the capability in `docs/usage/<expert>.md` (Summary / Purpose / Asks / Params / Returns / Pitfalls / Related), read at runtime by Elsa / the system bot; a missing, oversized card or unmentioned params -> `tests/test_usage_cards.py` red; `bin/gideon-dev usage check` uses the same check. Format: `docs/design/usage-cards.md`.
5. **Test**: offline tests cover normal, missing params, remote failure, replay and read-back mismatch; `bin/gideon-python -m pytest -q` fully green. Set status to `disabled`.
6. **Verify on real hardware**: read-only capabilities run once on their runs_on machine; writes need Alex present or a non-disruptive method (read-back rehearsal first, no write). Put the evidence in `verified` and set `enabled`.
7. **Placement**: scheduled work -> register in `config/services.toml` (with success criterion `success` and `max_silence`; overdue services push Bark via `bin/gideon-dev health check`, see `docs/design/service-health.md`) -> on the target machine `git pull && bin/gideon-dev deploy apply`.
8. **Close out**: go through the definition of done in `REVIEW_GUIDE.md`; update `progress.md`.

## Committing and pushing

- Code is changed only on the MacBook (later Friday); clones on Rusty / server only `git pull` (`git pull --ff-only`, ⛔ never commit there).
- Backlog changes (`bin/gideon-dev backlog …`) write the gideon DB on the Synology directly and **are not committed**; `planning/backlog/` is only a local cache (`docs/design/backlog-db.md`). DB ops: `backlog sync` / `backlog db status|migrate|import|compare`. `backlog reopen`, once confirmed in the DB, clears the dispatch park marks it voids (by reopen count, `docs/design/dispatch-selfheal.md`). Remaining blockers after 3 dev-review rounds: `backlog add` a follow-up item -> `backlog defer <follow-up id> --blocker <n|all>` to register the linked allowance for done (`docs/design/dev-review.md`, graded allowance section).
- One kind of change per commit; the message says "what was done + how it was verified". Commit only your own paths (`git add <paths…>`, ⛔ no `add -A` / `commit -a` / `git stash`): the repo root often has uncommitted changes from other sessions, and sweeping them in is blocked by the commit gate (`docs/dev/planning.md`, "commit hygiene"). Dispatched sessions work in their own worktree (`docs/design/dispatch.md`; `dispatch run|queue|start --engine auto|agy|codex|claude`, auto tries agy first, `docs/design/agy-dev.md`) and push with `git push origin HEAD:main`; leftovers via `bin/gideon-dev dispatch clean <id>`. The queue lives on the dispatch host (friday since 12-15; `dispatch tick`; on other hosts status/order/pause/resume forward to it, migrate with `dispatch move-to`, `docs/design/dispatch-friday.md`). In dispatch sessions (env `GIDEON_DISPATCH_SESSION`) `relay start|run` is a no-op; dispatch owns the watchdog (`docs/design/dispatch-repair.md`). The default `--session` for relay / quota only recognizes `CLAUDE_CODE_SESSION_ID` (`relay --engine agy` recognizes `ANTIGRAVITY_CONVERSATION_ID` and refuses directories without `.agents/hooks.json`); default session ids for receipt commands are in the `agy-hooks` card.
- pre-push runs the full suite before pushing (multiple local sessions queue; held commits are blocked; `docs/design/push-gate.md`); if red, fix it, ⛔ never `--no-verify`.
- Interventions when Alex is unhappy with Elsa / the system bot: `bin/gideon-dev doctor list|show|ledger|run|trigger|replay` (`docs/design/doctor.md`).
- Whether a push landed is decided only by `bin/gideon-dev landed HEAD` (rc 0 = on origin/main; rc 2 = undecidable, ⛔ don't treat it as not pushed and push again); if Alex says not to push yet -> `bin/gideon-dev push-hold set --reason '…'`.
- No manual deploy after pushing: the `repo-autosync-*` jobs on server / Rusty run `bin/gideon-dev deploy autosync` every 5 minutes -- if clean, `pull --ff-only`, rebuild the venv if dependencies changed, then `deploy apply` (including bootout + moving plists of retired launchd jobs, see `docs/dev/placement.md`, "retired services"); if the runtime worktree has changes (e.g. the check-in supervisor fixed coordinates) it doesn't pull and reports `dirty`, and gideon-dev brings the changes into the repo. To apply sooner, run the same command on that machine by hand.

## Adding an expert

Every capability (`expert` in `config/capabilities.toml`), scheduled service (`owner` in `config/services.toml`) and
feature card (`expert` in `docs/features/*.md`) must register an owning expert: not "who writes the code" but "who
decides how this behaves". If no existing expert fits (e.g. a brand-new data domain) -> add one; the full five-step
procedure (ownership -> survey of official capabilities -> collector -> generated md / knowledge / feature card -> hard
gates) is in `docs/dev/add-expert.md`; a commit changing code owned by an expert must also update its knowledge card or
feature card (escape hatch `Knowledge: n/a`, see the `expert-gate` card).

## Division of work with daily gideon

Daily gideon (the Qwen gateway) can only call enabled capabilities; it never changes code, registrations or deployments. New capabilities always go through gideon-dev and the flow above.

- New data sources / caches / stored credentials: register in `config/datasources.toml`, then `bin/gideon-dev gen` (generates `docs/generated/gideon-catalog.md`); the capability catalog is injected by code into every Qwen call, see the `capability-catalog` feature card.

- `bin/gideon-dev deploy reload`: compares the running version of local pm2 services with the latest version of their dependencies in the repo and swaps stale ones (after draining messages); autosync calls it every round; rc 1 = a swap failed.
- `bin/gideon-dev deploy restart-idle <service id>`: restarts a service only when it isn't processing messages (use it before any manual pm2 restart); inflight markers carry a pid, dead processes don't count as busy; feishu-bot replays leftover messages at startup.

Read-only family members (can look, can't change) are registered in `config/actors.toml [[profile]]`, see `docs/design/family-readonly.md`.

Filing and dedup: `backlog add` first checks open items for duplicates (override a false match with `--distinct <id>`); find items with `backlog search <terms…> [--with-done]` (`docs/design/backlog-dedup.md`).
