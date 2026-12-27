# Codex dev sessions (dispatch engine `codex`)

Goal: let Codex develop Gideon too (e.g. when the Claude accounts' weekly quota is nearly used up and Codex accounts have headroom).
dispatch / relay can start a dev session with `codex exec`; `coord_gate` recognizes it as a dev session and the gates
treat it exactly like Claude. The agy engine plugs into the same seam (`devengine.ENGINES` + session objects like
`Relay.codex`); ⛔ do not build a parallel mechanism.

## Off-the-shelf evaluation

- Candidates: (1) codex's own `codex exec --json` / `exec resume` (sessions, rollout, hooks all official); (2) dev-harness's codex_auto
  (account-switching scripts; rules forbid depending on it); (3) our own app-server JSON-RPC client. Maintenance: (1) follows codex upgrades; license: codex
  Apache-2.0, already installed; security: credential = a symlink to the auth.json delivered by the account pool (no refresh token), deleted after the run, no extra egress.
- Conclusion: build it — codex exec + hooks; account pick / switch / cooldown go through the account pool (`poolcodex.py`, same as runner tier 2); no app-server client of our own.

## Which engine (`devengine.choose`, the only place this is decided)

- auto follows the time window in `engine_prefs.toml`: inside the window `claude → agy → codex` (ops `claude → agy`), after it automatically back to `agy → codex → claude` (ops `agy → claude`); Claude weekly quota does not enter the decision, a hit quota moves on to the next engine.
  Details in `agy-dev.md` ("which engine" and "leg switching"). codex readiness is still `codex_ready` (`codex` found, an account not cooling down).
- Each choice is logged as `engine_choice` in `dispatch/events.jsonl` (engine / why / facts); `current.json` / `history.jsonl` carry `engine`.

## Source of truth and polling

- Codex accounts all live in the pool: `materialize` symlinks the pool-delivered `auth.json` into the session CODEX_HOME, `after_run` removes it; cooldown / retirement are decided by the pool; tier `codex.dev` is in the DB.
- Read once per task, no caching; `bin/gideon-dev dispatch status` / the session dir's `events.jsonl` show the choice and why.

## Deriving facts that change

- Window reset (`resets_at` passed) / data older than 8 days / no data for an account = assume headroom (prefer not to switch).
- Codex unblock time: `resets_at` of the exhausted window in rollout `token_count.rate_limits`; if unreadable, use relay's fallback wait.

## Launch (`codexdev.CodexSession`)

- CODEX_HOME = `<state dir>/dispatch/codex-home/<relay session id>` (0700, stable across resumes so the rollout survives account switches).
  We write `config.toml`: `approval_policy = never`, `sandbox_mode = danger-full-access` (needs git push / NAS DB / ssh),
  `features.hooks = true`, plugins / memory / multi-agent / browser off, `[projects."<worktree>"] trusted` (an untrusted project
  disables the whole `.codex/` layer, hooks included), shell environment excludes `GIDEON_DEV_CRED`, `[hooks.state] trusted_hash` for this repo's hooks
  (take currentHash from `hooks/list`, start only if all read back trusted, else try the next engine; redone every resume round; `codex-hook-trust-mechanism.md`, dispatched sessions section).
- Preparing a newly dispatched session prunes `codex-home`: only session dirs whose directory and contents are untouched for 14+ days with no watcher (sibling symlinks / plain files kept).
  Relay lock and dispatch state are rechecked first; contents are deleted through an open directory descriptor.
- First round: `codex exec -C <worktree> -m <codex.dev> -c model_reasoning_effort=… --dangerously-bypass-approvals-and-sandbox
  --dangerously-bypass-hook-trust --json -` (prompt on stdin); resume: `codex exec resume <thread_id> …` with the same args.
  The hook-trust bypass is passed only by our own launcher (hook source = this repo's `.codex/hooks.json`), a second line besides real trust of the session dir.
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
  → LIMITED / AUTH / FATAL / TRANSIENT as judged by the pool (`codex.classify`, unreachable = TRANSIENT); else ACTIVE.

## Edge cases

- State: this round's `--json` output is authoritative for the round (a resume can fail before writing task_started, leaving the previous round's
  task_complete at the rollout end); a rollout task_started newer than this round's output = someone resumed again outside, trust the rollout only; unblock time only from this round's rate_limits.
- Accounts: `pick()` only chooses, nothing on disk; `materialize()` writes auth.json right before launch and it is deleted afterwards; `relay stop` deletes it,
  and before a new codex session `sweep_auth` clears leftovers of sessions whose watcher is gone; a rate limit / auth failure before the first round writes a
  rollout → cool down that account and try the next (only the first time sleeps waiting for an account).
- Processes: timeout / `relay stop` freezes then kills the process tree (`kill_tree`; daemonized processes cannot be followed); the first round also takes `Relay.guard`.
- Check the worktree before launch (`worktree_ready`: `.codex/hooks.json` must structurally route apply_patch / Bash to codex-pre and Bash to codex-post,
  and the code must contain devcred.py); otherwise fall back to claude (recorded in why); dev credential cannot be renewed → block.
- codex-pre: `apply_patch` only takes the patch branch; a patch header inside a Bash body still goes through the shell gate; relative patch paths resolve
  against the session cwd, and `*** Move to:` targets count as write targets. Receipts: concurrent hooks of the same session merge under a lock, keyed by the hash of the compared content.

## Agent fallback

- codex fails to start / no rollout → unverified, not handed to relay (as with Claude); all accounts cooling → relay sleeps to the earliest thaw;
  auth failure only reports `auth_failed` to the pool (⛔ no local token refetch); if auto cannot pick codex, claude is used.

## What will change / what to do when it breaks

- codex changes `--json` event names / rollout format / hook input: samples in `tests/test_codex_dev.py` follow codex 0.172; after upgrades rerun
  the out-of-repo probe (see "Verified") and compare; undecidable state = ACTIVE (wait, never resume by mistake). Add new engines in `devengine`.

## Verified

- codex 0.172 out-of-repo probe: inputs of all four hook events, hooks inherit env vars, the shell has `CODEX_THREAD_ID`,
  Stop block continues one round (second time `stop_hook_active=true`), `exec resume` on another account keeps the thread.
- `prune_homes` on a real dispatched `codex-home`: nothing removed when nothing is old, the current session's relay lock still held.
