# Background-work gate for unattended sessions

Mirrors the dev harness's `require-sync-agent-dispatch` (PreToolUse) and `require-foreground-wait` (Stop), reusing their measurements, with the
correct paths adapted to the local Claude Code 2.1.302. Code `src/gideon/dev/bggate.py` (pure functions) + `src/gideon/dev/hooks.py` (IO), wired in
`.claude/settings.json`, tests `tests/test_bggate.py`.

## Why

Sessions started by dispatch are `claude -p` (headless): the process exits when the turn ends, and nothing wakes it up when background work finishes.

- **Background Agents lose work**: a main session handed the whole implementation to a background agent, said "I'll be notified when done" and
  ended the turn; the background agent was killed with it about 600 s later (measured 588 / 596 / 596 / 599 / 602 s), leaving half-done changes
  unattended in the worktree. Since 2.1.195 Agent's `run_in_background` **defaults to background**, silently inverting "dispatch an agent then finish up".
- **Foreground commands silently moved to the background**: a full pre-push run exceeded 600 s, the harness moved it to the background, the agent
  wrote "I'll be re-invoked" and stopped, and the push was killed. Nothing shows in `tool_input`, so PreToolUse can't see it; only `background_tasks`
  in the Stop input (the harness's own registry) does.

## Rules

| When | Situation | Result |
| --- | --- | --- |
| PreToolUse `Agent` / `Task` | headless, `run_in_background` not explicitly `false` (incl. default, unreadable input) | **block** (exit 2); correct path: explicit `"run_in_background": false`, wait synchronously |
| PreToolUse `Monitor` | headless | allow + `additionalContext` reminder (visible to the agent) |
| PreToolUse `Bash` | headless, `run_in_background` explicitly true (`true` / `"true"` / `1`) | allow + `additionalContext` reminder |
| Stop | headless, `background_tasks` has items not in a terminal state (`completed/failed/killed/stopped`) | **block** (`{"decision":"block","reason":…}`), naming task ids |
| Stop | no `background_tasks` in the input | allow, stderr notes "undecidable" |
| Any | interactive session / unknown entrypoint | silently allow |

- headless: env `CLAUDE_CODE_ENTRYPOINT == "sdk-cli"` (hooks inherit the claude process env; `claude -p` is sdk-cli, the interactive TUI is cli).
- Why Monitor / background Bash aren't blocked: the convention is "allowed -- but anything started in the background must be waited for in the
  foreground within the same turn, and the gate moves to Stop time"; the harness also forbids foreground commands starting with a long sleep, so
  Monitor + an until loop is a legitimate way to wait. Blocking the start has no correct path; blocking the stop does -- so the gate is at Stop.
- `stop_hook_active` grants no exemption: if the agent says one sentence and tries to stop again, it is blocked again; Claude Code has its own
  consecutive-block cap (`CLAUDE_CODE_STOP_HOOK_BLOCK_CAP`, default 8), so the gate doesn't count rounds.
- Escape hatch `GIDEON_ALLOW_BACKGROUND=1`: honoured only from the launcher's env (an export inside the session doesn't reach hooks), and logged.

## Differences from the dev harness

- **No TaskOutput**: 2.1.302 removed the tool ("the TaskOutput tool was removed. Read a background task's output file with the Read tool instead").
  The harness's "foreground-wait with `TaskOutput(task_id, block=true)`" doesn't work here; the correct path is a foreground
  `Bash(command="for i in $(seq 1 55); do <done condition> && break; sleep 10; done", timeout=600000)` (repeat if not done, ⛔ don't start with
  sleep), Read the output file, or `TaskStop`. In headless mode completion notices arrive after the next tool result (confirmed from a transcript).
- Reminders use `additionalContext` (supported by 2.1.302 PreToolUse); the harness writes stderr + exit 0, which the agent doesn't see.
- The harness's "cheap read-only agent dispatch" leg isn't included (unrelated to headless).

## Scope

- Only `Stop` is registered, not `SubagentStop`: the parent session is still alive when a sub-agent ends.
- Bare processes started by the agent with `nohup … &` aren't in the registry and are invisible here (orphan processes belong to the shell discipline gate).
- `session_crons` (ScheduleWakeup / CronCreate) aren't judged: no calibration samples in headless mode.
- A user-level `~/.claude_all/settings.json` on the MacBook still carries the dev harness's two global hooks, which also fire in this repo's
  sessions; Gideon doesn't rely on them (server / rusty may not have them, and their correct path points to the removed TaskOutput).

## Browser TaskSpace close-out (this session only)

The Mac browser (`ego-browser`) TaskSpaces carry `ownership` (`agent` / `user`). Spaces opened by an agent occupy tabs until `finish`ed. After the
background gate, the Stop hook calls `egogate.decide_stop(payload)`, **blocking only spaces opened / claimed by this session and still owned by the agent**:
1. Read the payload's `transcript_path` and `subagents/*.jsonl` in the same-named dir (sub-agent spaces count for the session), and find the
   `ego-browser nodejs` scripts this session ran (Bash commands + output; script files referenced via `<` / `import('file://…')` too). No claims ->
   allow without contacting the browser.
2. Only then run `listTaskSpaces()`; this session's spaces (by name / id) still owned by `agent` -> `{"decision":"block"}`, naming the `id` with
   `taskSpace(<id>)` + `finish({ keep: [] })` (claimed user spaces get `keep: "all"`, only returning control).

Why: other agents use the same browser, and the old rule ("any agent space on this machine") blamed this session for others' spaces (list entries
only have `{createdBy, id, name, ownership, profileId, profileName, recentTabTitles, taskId}` with no session id, so the session's own transcript
is the only evidence).

Claim rules (`fold_claims`, literal-based; when unsure, **miss rather than misattribute**):
- `taskSpace("name")` / `claimTaskSpace(…)` / `takeOverTaskSpace(…)` = open / claim; arguments as literals, `const X = literal`, `-e "…\"name\"…"`.
- `taskSpace(id)` counts only for ids this session claimed (incl. re-taking after finish); **looking at someone else's space isn't a claim**;
  claim / takeOver branches in skill templates alongside `taskSpace(same id)` are untaken branches.
- `taskSpaceId` / `spaceId` printed by scripts that open / claim belong to the session (not if they looked at others' spaces or connected to more
  than one instance); name + id pin it (same-name reopens by others, id reuse after restart don't count).
- Spaces this session finished are removed (receipt, or `.finish(` with a result and no error in a single-space script), ordered by result time.
- Excluded: named instances `--ego-server-name`, `ssh`-prefixed (remote), text inside other commands' heredocs, commands blocked by hooks /
  permissions (`is_error` not starting with `Exit code`); referenced script files only if regular files unchanged since the result.
- ⛔ Other sessions' / the dev harness's spaces are never blocked or closed; the gate never finishes anything itself. Browser not installed
  (server / rusty) -> allow without reading transcripts; unreadable transcript / 20 s timeout / list failure -> allow. Applies to interactive and
  headless sessions; `stop_hook_active` grants no exemption; the deny ledger calls it `ego-stop`.
- Not recognized (missed = allowed): quoted `bash -c '…'`, relative script paths, browser use inside `bash <<EOF`. A 15MB transcript takes 0.24 s on server.

### Build vs. buy

Use the browser's own `listTaskSpaces()` / `ownership` / `finish()` (free) and the dev harness's `lib/egospaces` conventions (not imported); build only a thin Stop decision layer (pure functions + an injected lister).
