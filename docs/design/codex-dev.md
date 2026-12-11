# Codex dev sessions (dispatch engine `codex`)

Goal: let Codex develop Gideon too, so work continues when the Claude accounts' weekly quota is nearly used up.
dispatch / relay can start a dev session with `codex exec`; `coord_gate` recognizes it as a dev session and the gates
treat it exactly like Claude. The agy engine plugs into the same seam (`devengine.ENGINES` + session objects like
`Relay.codex`); ⛔ do not build a parallel mechanism.

## Options considered

- Candidates: (1) official `codex exec --json` / `exec resume` (sessions, rollout, hooks); (2) dev-harness's codex_auto
  (rules forbid depending on it); (3) our own app-server JSON-RPC client. codex is Apache-2.0; tokens only go into a managed
  auth.json (no refresh token), deleted after the run.
- Decision: (1) + hooks; account switching / cooldown reuse the runner's NAS source of truth.

## Which engine (`devengine.choose`, the only place this is decided)

- `--engine auto|claude|codex` (CLI; defaults to env `GIDEON_DEV_ENGINE`, then auto; the Python `Dispatcher` defaults to claude).
- auto: **every** managed Claude account's weekly quota ≥ `SWITCH_PCT` (90) → codex; all Claude accounts cooling down → codex; otherwise claude.
- Codex not ready (no binary / all accounts cooling) → claude, reason logged; ops tasks are claude-only.
- Logged as `engine_choice` in `dispatch/events.jsonl` (engine / why / per-account quota); `current.json` / `history.jsonl` carry `engine`;
  with all Claude accounts cooling, `_preflight` / `tick` stop waiting for Claude.

## Sources of truth and polling

- Claude weekly quota: `~/services/ai_usage/data/claude_usage.json` (`seven_day`, from the ai-usage exporter); read-only.
- Codex accounts: NAS `dev_harness_secret.codex_auth` (`agents.creds`); cooldowns shared with runner tier 2; tier `codex.dev` in the DB;
  retired accounts filtered by `_rows` (`agy-leg.md`).
- Read once per task, no caching; `bin/gideon-dev dispatch status` / session `events.jsonl` show the choice and why.

## Deriving facts that change

- Window reset (`resets_at` passed) / data older than 8 days / no data = assume headroom (prefer not to switch).
- Codex unblock time: `resets_at` of the exhausted window in rollout `token_count.rate_limits`; if unreadable, use relay's fallback wait.

## Launch (`codexdev.CodexSession`)

- CODEX_HOME = `<state dir>/dispatch/codex-home/<relay session id>` (0700, stable across resumes so the rollout survives account switches).
  We write `config.toml`: `approval_policy = never`, `sandbox_mode = danger-full-access` (needs git push / NAS DB / ssh),
  `features.hooks = true`, plugins / memory / multi-agent / browser off, `[projects."<worktree>"] trusted` (an untrusted project
  disables the whole `.codex/` layer, hooks included), shell environment excludes `GIDEON_DEV_CRED`.
- New sessions prune `codex-home`: only session dirs untouched for 14+ days with no watcher (symlinks / plain files kept); relay lock and
  dispatch state are rechecked first, deletion goes through an open directory descriptor.
- First round: `codex exec -C <worktree> -m <codex.dev> -c model_reasoning_effort=… --dangerously-bypass-approvals-and-sandbox
  --dangerously-bypass-hook-trust --json -` (prompt on stdin); resume: `codex exec resume <thread_id> …` with the same args.
  The hook-trust bypass is passed only by our own launcher (hook source = this repo's `.codex/hooks.json`): dispatched sessions **always** hit the gates.
- Accounts: `CodexSessionAuth` writes the chosen account's managed `auth.json` (knowledge card codex-managed-auth-no-refresh) into CODEX_HOME
  before each round and deletes it after; on a rate limit, cool down until the unblock time and switch accounts. The thread id comes from the first
  round's `thread.started`, stored in the session dir's `codex.json`; the relay session id stays our uuid (`relay done --session` / `GIDEON_DISPATCH_SESSION` stay aligned).

## Identity (`devcred.py`, environment variable + file, both required)

Codex has no `--agent`, and hook input has no `agent_type`. dispatch issues a one-shot credential per codex session: env `GIDEON_DEV_CRED` =
random token (hooks are codex child processes and inherit it; excluded from the shell tool environment); file `<state dir>/devcreds/<sha256(token)>.json`
(0600, owned by the user): backlog item, expert, worktree, engine, expiry; renewed before each round, deleted when the session ends.
`hooks.expert_of` / `dev_expert_of` consult it when there is no `agent_type` / `agent_id`: token matches, not expired, worktree = this repo root and a
linked worktree (the main clone is not accepted) → judged as the credential's expert. Interactive Codex / the main session lack the variable → code dirs still blocked.
The same user can impersonate it with the token — like running `claude --agent gideon-dev`; it stops casual edits, not adversaries.

## Hooks (codex 0.172, verified input same as Claude: `session_id` / `tool_name`=Bash|apply_patch / `tool_response`)

- SessionStart / PreToolUse entries are left untouched (changing them invalidates the trusted hash, see `codex-hook-trust-mechanism.md`).
- PostToolUse → `hook codex-post` (`codexgate.post`): Bash output containing the **entire** body of an in-repo file (≤ 20000 bytes) → full-read receipt
  (`cat` counts; `sed -n 1,80p` reads only part and does not; truncated output does not); apply_patch on a feature card = read; on `config/*.toml` triggers gen.
- Stop → `hook codex-stop` (`codexgate.stop`): dispatched session has no done / blocked marker and not `stop_hook_active` →
  `{"decision":"block"}` so it keeps working or wraps up (pushed once; codex continues one more round).
- Rate-limit watch: relay reads `sessions/**/rollout-*-<thread>.jsonl`: last `task_complete` = ENDED; this round's `--json` `turn.failed` / `error`
  → LIMITED / AUTH (`agents/acctfault.py`) / FATAL / TRANSIENT via the runner vocabulary; else ACTIVE.

## Edge cases

- State: this round's `--json` output is authoritative for the round (a resume can fail before writing task_started, leaving the previous round's
  task_complete at the rollout end); a rollout task_started newer than this round's output = someone resumed again outside, trust the rollout only; unblock time only from this round's rate_limits.
- Accounts: `pick()` only chooses, nothing on disk; `materialize()` writes auth.json right before launch and it is deleted afterwards; `relay stop` deletes it,
  and before a new codex session `sweep_auth` clears leftovers of sessions whose watcher is gone; a rate limit / auth failure before the first round writes a
  rollout → cool down that account and try the next (only the first time sleeps waiting for an account).
- Processes: timeout / `relay stop` freezes then kills the process tree (`kill_tree`); the first round also takes `Relay.guard`.
- Check the worktree before launch (`worktree_ready`: `.codex/hooks.json` must structurally route apply_patch / Bash to codex-pre and Bash to codex-post,
  and the code must contain devcred.py); otherwise fall back to claude (recorded in why); dev credential cannot be renewed → block.
- codex-pre: `apply_patch` only takes the patch branch; a patch header inside a Bash body still goes through the shell gate; relative patch paths resolve
  against the session cwd, and `*** Move to:` targets count as write targets. Receipts: concurrent hooks of the same session merge under a lock, keyed by the hash of the compared content.

## Fallback and change risk

- codex fails to start / no rollout → unverified, not handed to relay; all accounts cooling → relay sleeps to the earliest thaw; auth failure → refetch, then cool down and switch.
- Test samples in `tests/test_codex_dev.py` are from codex 0.172 (verified with an out-of-repo probe: all four hook inputs, env inheritance,
  Stop block continues one round, `exec resume` on another account keeps the thread). After upgrades rerun the probe; undecidable state = ACTIVE.
