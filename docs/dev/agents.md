# Multi-agent support (Claude Code / Codex / Qwen / agy)

Rules and entry points exist once; each agent only differs in wiring. Unified hook entry: `bin/gideon-dev hook <event>` (reads JSON on stdin; exit 2 = block, stderr tells the agent how to fix it).

| | Claude Code | Codex | Qwen Code |
| --- | --- | --- | --- |
| Entry file | `CLAUDE.md` → `@AGENTS.md` | `AGENTS.md` (read natively) | `QWEN.md` → reads AGENTS.md |
| Hook config | `.claude/settings.json` | `.codex/hooks.json` (runs only when trusted) | `.qwen/settings.json` (not installed, to be verified) |
| Session-start injection | `hook session-context` | `hook session-context` | `hook session-context` |
| Write gate | `hook pre-write` (Write/Edit/MultiEdit) + `hook pre-bash` (shell writes) | `hook codex-pre` (apply_patch + shell writes) | `hook qwen-pre` (write_file / edit / run_shell_command) |
| Read receipts | full read with the Read tool → recorded by `hook post-read` | `bin/gideon-dev context --files … --session <id>` | read_file → `hook post-read`; or same as Codex |
| Forbidden-command gate | `hook pre-bash` | `hook codex-pre` (shell) | `hook qwen-pre` (run_shell_command) |
| Shell discipline gate | `hook pre-bash` | `hook codex-pre` (shell) | `hook qwen-pre` (run_shell_command) |
| Background-work gate (headless) | `hook pre-agent` + `hook pre-bash` + `hook stop` | none | none |
| Expert definitions | `.claude/agents/gideon-*.md` (generated) | reads the same md files | same |

agy (Antigravity): `.agents/hooks.json` wires `hook agy-session-start|agy-pre|agy-post|agy-stop` (`agyhooks.py` only translates the protocol; the rules are the same); expert cards `.agents/agents/gideon-*.md` (generated, with the agy tool list); gate-by-gate comparison in `docs/design/agent-gate-parity.md`.

The required reading list includes the matched feature cards (`docs/features/`); open backlog items on those cards are only hinted, not required reading; mechanism, budget and commit-gate receipts in `docs/dev/features.md`, backlog linkage in `docs/design/backlog-db.md`.

Forbidden-command gate (`hooks.bash_violation`, one copy for all three): `--no-verify` / `commit -n` / force-push to main / **stash-creating `git stash`**
(bare / push / save / `-u`; `list` / `show` / `pop` / `apply` are read-only or restore paths and allowed). Recognizes the shapes `git -C <dir>`,
`VAR=… git`, `env … git`. A stash sweeps up other sessions' uncommitted changes in the same worktree -- for a clean tree use dispatch's
separate worktree; to drop your own changes use `git restore`. The same entry then runs the shell discipline gate (`shellgate.py`): hook bypasses / pipes swallowing exit codes / pkill by name / `jobs -p` reaping / backticks in prose; see `docs/design/shell-gate.md`. Writes allowed by the write gate are also recorded in the claim ledger for the commit-hygiene gate (`docs/dev/planning.md`); shell commands only record certain write targets (`bashwrite.write_targets(sure_only=True)`), and literals guessed from inline interpreter code only pass through the write gate without being recorded.

## Shell writes also go through the write gate

`pre-bash` / `codex-pre` use `src/gideon/dev/bashwrite.py` to find write targets in a shell command (redirects, `tee`, `sed -i`,
`cp`/`mv`/`rsync` targets, `rm`, nested `bash -c`, path literals in inline `python`/`node` code, variables assigned in the same
command); in-repo targets go through the write gate like the Write tool. A command that definitely writes but whose target is
unknown is blocked if it runs inside the repo (`docs/design/bash-unknown-base.md`). Read-only commands pass. Best effort: running a
script file is not recognized -- pre-push remains the last line of defence.

## The main session only coordinates; code goes to gideon-dev sessions

Design decision: the Claude **main session** at the repo root only coordinates (backlog, progress, knowledge, docs, dispatching);
edits to `src/` `services/` `tests/` `bin/` `githooks/` `.claude/agents/` (source of truth `hooks.CODE_DIRS`; the last entry also blocks
non-dev expert sessions, so they cannot delete their own index pack to bypass the expert reading gate) are always blocked, and the message points to
`bin/gideon-dev backlog intake '<one sentence>'` (one-sentence requests are split automatically, see `docs/design/intake.md`:
split by ownership into a code change and a config change with dependencies; if it cannot split, follow its reason and use `backlog add … --auto`) ->
`bin/gideon-dev dispatch run|start <id>` (`docs/design/dispatch.md`). For one-liners like "add xxx to HA", the main session always
goes through intake first rather than deciding itself how many items to split into or whom to dispatch to.

Measured hook inputs (`session_id` / `agent_type` / `agent_id` per scenario in Claude Code 2.1.302): `docs/design/agent-hook-inputs.md`.

Rule (`hooks.is_dev_session`): top level uses `agent_type`; sub-agents use the parent session's role record (written only by hooks) --
see "sub-agent identity" in `docs/design/agent-hook-inputs.md` (reads and writes go through per-level dir fds; soft / hard links are not followed; `git clean -x` including other worktrees is blocked too). A `gideon-dev` sub-agent started by the main session is still blocked.
Bash code writes are blocked the same way (targets from `bashwrite`; unknown target but writing inside the repo -> the main session is blocked too). The SessionStart banner also differs by identity; the injected open backlog is read from the NAS DB, and when it comes from cache / the outbox has unsent operations a warning is listed first; sessions started by dispatch (env `GIDEON_DISPATCH_SESSION`) are no longer told to `relay start` (dispatch supervises itself, `docs/design/dispatch-repair.md`).

Codex / Qwen inputs have no agent_type and count as the main session (dispatch's Codex dev sessions carry a one-shot dev credential, `docs/design/codex-dev.md`); agy uses `--agent` from the parent argv.

## Domain coordination gate

The main-session gate covers "editing in-repo code"; it does not cover the main session / another expert session running a write capability directly with `bin/gideon run`, or `ssh`-ing to
HA/NAS/Rusty/server for non-read-only operations. The domain coordination gate (`domaingate.py`) closes that gap: its block message points to
`bin/gideon-dev ask <expert>` (starts a session with that expert's identity to do it). All three CLIs go through it; dev sessions are unaffected.
Rules and exceptions in `docs/design/domain-gate.md`; `ask` itself in `docs/design/ask.md`.

## Expert reading-pack gate

The domain coordination gate decides "should this expert do this at all" (same domain is allowed); the expert reading-pack gate (`expertgate.py`) decides "has the expert read
its own responsibility boundaries and the usage doc of the capability it is about to use" -- an expert session (`mode=specialist`) that has not read its index pack
(`.claude/agents/<id>.md`) is blocked from `bin/gideon run` / `ssh <managed host>`; calling a capability without having read its usage doc
(the feature card owning that capability's handler) is blocked too, **including capabilities in the expert's own domain**. The main session, `gideon` (daily assistant) and
`gideon-dev` (dev sessions) are outside this gate. Codex / Qwen record receipts with `bin/gideon-dev expert context --expert <id>
[--capability <cap>]`. Size caps (index <= 6KB, knowledge card <= 1.5KB, capability usage doc <= 4KB, both together <= 8KB) are hard-coded
and can only be met by splitting. Rules in `docs/design/expert-gate.md`.

## Write gate on non-dev hosts

`docs/dev/placement.md` says "only edit code on the MacBook (later Friday); clones elsewhere only `git pull --ff-only`" -- this is now
a gate: on non-dev hosts (outside `hostid.DEV_HOSTS`; unknown identity counts as non-dev) the **main worktree** (not the linked worktree dispatch creates under
`~/.local/state/gideon/worktrees/<id>`) blocks all in-repo writes / `git commit`, regardless of whether the session is
`gideon-dev` -- dispatch's own worktrees are unaffected (`machinegate.is_linked_worktree` checks whether `.git` is a file or a
directory, independent of host identity). Besides the three CLI hooks (`pre-write` / the commit leg of `pre-bash` / `codex-pre` / `qwen-pre`,
all via the same `hooks.pre_write` / `hooks.bash_violation`), `githooks/pre-commit` is a channel-independent backstop.
Escape hatch `GIDEON_ALLOW_REPO_WRITE_ON_NONDEV=1` (logged). Rules and design in `docs/design/machine-gate.md`.

## Background-work gate for unattended sessions

In headless mode (`claude -p` / dispatch) background Agents are blocked, Monitor / background Bash with output are allowed, and Stop is blocked while background tasks registered with the harness are still running;
interactive sessions are unaffected. Rules, incident basis, and differences from dev-harness (2.1.302 has no TaskOutput) in `docs/design/headless-gate.md`.

## Gate denial ledger

`hooks.main` records every block (rc=2 / Stop decision=block) in `.rules-gate/deny-ledger/<session>.jsonl`; from the 3rd block of the same gate in the same session the message adds "stop, think it through / report", and the 5th automatically does `backlog add` for a gap item. Rules and thresholds in `denyledger.py`, design doc `docs/design/deny-ledger.md`.

## Wiring principles

- Hooks depend only on public input fields (`session_id`, `tool_name`, `tool_input`), never on an agent's session files.
- If a hook itself crashes it allows and logs to `.rules-gate/errors.log` (only the crashed gate lets through; domain / reading gates block when they cannot decide, `docs/design/hook-gate-errors.md`); only a malformed rule file blocks.
- The last machine gate is always git pre-push (agent-independent).
- Codex silently skips this repo's hooks until they are trusted (no error, no block); trust mechanism and cross-host detection in `docs/design/agent-gate-parity.md`.
