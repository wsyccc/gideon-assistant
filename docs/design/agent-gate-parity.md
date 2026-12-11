# Same gates for all four agents

Design decision: the hard gates treat Claude / Codex / Qwen / Antigravity (`agy`) identically. git hooks (pre-commit /
commit-msg / pre-push) are CLI-independent; differences exist only in each CLI's own tool-hook layer
(`.claude/settings.json` / `.codex/hooks.json` / `.qwen/settings.json` / `.agents/hooks.json`), compared below.

## Gate-by-gate comparison

Event wiring: Claude uses `pre-write` + `pre-bash` + `pre-agent` + `stop`; Codex `codex-pre`; Qwen `qwen-pre`;
agy `.agents/hooks.json` -> `agy-session-start` / `agy-pre` / `agy-post` / `agy-stop` (`src/gideon/dev/agyhooks.py`).

| Gate | Claude | Codex | Qwen | agy | Notes |
| --- | --- | --- | --- | --- | --- |
| Rules write gate | ✅ pre-write / pre-bash | ✅ codex-pre | ✅ qwen-pre | ✅ agy-pre | `hooks.pre_write`, one shared check (`rules.py`); agy via `agy-post`, Codex via `codex-post` (only output containing the whole body counts, `codexgate.post`) record receipts for full reads |
| Feature cards / read budget | ✅ (required list includes matching cards) | ✅ | ✅ | ✅ | Same; `features.py` merged into `rules.required_for`; `commit-msg` reads `ANTIGRAVITY_CONVERSATION_ID` |
| Forbidden-command gate | ✅ pre-bash | ✅ codex-pre (shell branch) | ✅ qwen-pre (shell branch) | ✅ agy-pre (run_command) | `hooks.bash_violation`, shared by all four |
| Shell discipline gate | ✅ pre-bash | ✅ codex-pre (shell branch) | ✅ qwen-pre (shell branch) | ✅ agy-pre (run_command) | `shellgate.py`, at the end of `bash_violation`, shared |
| Main-session coordination gate | ✅ pre-write / pre-bash | ✅ codex-pre (interactive always blocked; dispatch sessions recognized by a one-time dev credential) | ✅ qwen-pre (always blocked) | ✅ agy-pre | `hooks.coord_gate`; Claude looks at `agent_type`; agy checks the parent `agy` process argv (`--agent <id>` can't be forged from Bash inside the session); bare `agy` = main session, code dirs blocked; `agy --agent gideon-dev` allowed |
| Domain coordination gate | ✅ pre-bash | ✅ codex-pre (shell branch) | ✅ qwen-pre (shell branch) | ✅ agy-pre (run_command) | `domaingate.py`, shared |
| Expert required-reading gate | ✅ pre-bash | ✅ codex-pre (shell branch) | ✅ qwen-pre (shell branch) | ✅ agy-pre (run_command) | `expertgate.py`; reading `.claude/agents/<id>.md` or `.agents/agents/<id>.md` both record receipts |
| Background-work gate | ✅ pre-agent / stop | ❌ no matching event | ❌ no matching event | ✅ agy-pre (`IsDaemon`) / agy-stop (`fullyIdle`) | headless agy (`-p` or `GIDEON_AGY_HEADLESS=1`) blocks `run_command(IsDaemon=true)`; Stop with `fullyIdle=false` is sent back |
| Browser close-out gate | ✅ stop | ❌ (Stop only wires the dispatch close-out gate `codex-stop`: a dispatch session without a done / block mark is pushed once) | ❌ no Stop hook | ✅ agy-stop (main transcript only) | `egogate.decide_stop(claims_of=agyhooks.agy_session_claims)`: agy's transcript format differs (`run_command`/`CommandLine`), parsed separately into the same `fold_claims`; blocks become agy `{"decision":"continue"}` |
| Deny ledger | ✅ hooks._ledger | ✅ | ✅ | ✅ | agy `deny`/`continue` also go into `denyledger`: 3rd time says stop, 5th files a gap |

Gaps that existed and were fixed: the `apply_patch` branch of `codex-pre` called only `pre_write`, skipping `coord_gate`;
the shell branch of `codex-pre` called `bash_pre_write` without `data`, so `coord_gate` was always skipped; both `qwen-pre`
branches also skipped `coord_gate`. Fix in `src/gideon/dev/hooks.py`:

- `codex-pre` `apply_patch` branch: `coord_gate(data, files)` first; if blocked, `pre_write` is not reached.
- `codex-pre` / `qwen-pre` shell branches: `bash_pre_write(..., data=data)` (previously omitted; `bash_pre_write` already
  calls `coord_gate` when `data is not None`, so passing it aligns them without duplicating logic).
- `qwen-pre` write_file/edit branch: `coord_gate(data, [target])` first.

Behaviour: Codex / Qwen hook input **never** has `agent_type` (neither CLI has the concept of a sub-session with an identity),
so `coord_gate` always treats them as the main session and always blocks writes to `src/` `services/` `tests/` `bin/` `githooks/` `.claude/agents/`
-- deliberately: hand-run `codex exec` / Qwen editing these dirs must also go through dispatch; switching CLIs doesn't loosen anything.
The only exception is the Codex dev session started by dispatch itself: its process environment carries a one-time dev credential
(`devcred.py`; the token matches a 0600 credential file in the state dir, not expired, worktree = this repo root) and is judged by the
expert in the credential, see `docs/design/codex-dev.md`. When Gideon's own `gideon.agents.runner` (unified caller, `docs/design/agents.md`)
calls Codex it disables `[features] hooks = false` in `config.toml` entirely (`src/gideon/agents/codex.py::OFF_FEATURES`), so these hooks
never run -- this design governs **hand-run** `codex` / a future Qwen CLI, not Gideon's own model-calling path.

Test locks in `tests/test_rules.py`: `test_codex_pre_gates_coord_gate_on_apply_patch`,
`test_qwen_pre_gates_coord_gate_on_write`, `test_codex_pre_shell_gates_coord_gate`,
`test_qwen_pre_shell_gates_coord_gate` (red when any codex-pre / qwen-pre branch skips coord_gate).

## Hook input measurements

Measurements for Claude (`session_id` / `agent_type` / `agent_id` in each scenario) and agy (tool arguments, transcript, `-p` semantics, session variables, sub-agents) are in `docs/design/agent-hook-inputs.md`.
One deliberate difference from Claude: the interactive agy main session does **not** get the `mainsession` privileges (ssh changes / committing on behalf), because sub-agent hook input can't be told apart from the main session.

## Codex hook trust (untrusted = silently skipped, no error, no block)

The main-session coordination row implies one extra precondition for Codex compared with Claude -- **whether the hooks are trusted**. The trust storage format, hash algorithm,
how it covers worktrees, why trust is not written automatically, and measurements on server / rusty are in
`docs/design/codex-hook-trust-mechanism.md` (split out because of the page limit).
