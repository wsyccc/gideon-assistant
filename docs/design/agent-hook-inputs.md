# Measured CLI hook inputs (Claude / agy)

Split out of `docs/design/agent-gate-parity.md` (page limit): the gate-by-gate table stays there; this page holds measured hook inputs and the changes based on them.

## Measured Claude hook input

Measured with Claude Code 2.1.302 and a hook in a temp dir that dumps stdin verbatim:

| Scenario | `session_id` | `agent_type` | `agent_id` |
| --- | --- | --- | --- |
| Main session (`claude -p`) | this session | none | none |
| `claude -p --agent X` (SessionStart and every PreToolUse) | this session | `X` | none |
| `--resume` of a `--agent X` session without `--agent` | original session | PreToolUse still `X`; **SessionStart has none** | none |
| Sub-agent (type X) started by the main session | **the parent's** | `X` (the sub-agent's own) | present |
| general-purpose sub-agent started by a `--agent X` session | the parent's | `general-purpose` | present |

## Sub-agent identity: the parent session's role record

Rule (`hooks.is_dev_session`): top level (no `agent_id`) checks `agent_type == "gideon-dev"`; a sub-agent checks whether its parent
was recorded as a dev session -- top-level sessions record their identity on every SessionStart / PreToolUse in
`.rules-gate/roles/<session_id>` (a resumed SessionStart has no agent_type and doesn't erase it). So a `gideon-dev` sub-agent started by
the main session is still blocked, while sub-agents started by a dev session are allowed.

**Role records are written only by hooks.** Otherwise a session could write "gideon-dev" into its record and start an Agent whose
sub-agent bypasses the main-session / domain gates. Now:

- Any write to the roles dir via Write / Edit / NotebookEdit / Codex patch / Qwen / agy (including symlinks, case variants, wildcards,
  replacing the whole `.rules-gate`) is blocked first in `coord_gate` (`hooks.role_path_hit`); a roles dir replaced by a symlink is not followed.
- Shell text naming it (after removing quotes / backslashes and folding `/./` and duplicate `/`) is blocked by `bash_violation`
  (`hooks.forges_role`; reads too -- use the Read tool; commit messages mentioning it use `git commit -F <file outside the repo>`).
  Wildcards on the `.rules-gate` segment count; matching is per simple-command segment (`bashwrite.segments`), and both names must
  appear in the same segment.
- `git clean -x/-X` is `rm -rf .rules-gate`: starting points are resolved by `bashwrite.git_clean_starts` (following `cd` / `-C` /
  absolute git / `bash -c` / `eval`; option parsing respects `-e`, `--no-dry-run`, unique long-option prefixes); covering this repo's or the
  start worktree's `.rules-gate`, or undecidable (wildcards / `:` magic / changed worktree incl. inherited GIT_WORK_TREE / GIT_DIR) -> blocked.
- `pre-agent` re-records the parent role from the CLI-provided agent_type, invalidating any record altered by an unrecognized write.
- Record IO (`_read_role` / `_write_role` / `_drop_role`) opens each level from `.rules-gate` with `O_NOFOLLOW | O_DIRECTORY` and works
  relative to directory fds: a missing level or symlink is not honoured (read / delete = absent; write raises and the sub-agent isn't started,
  ⛔ never writing outside the repo); only regular files with link count 1 (`O_NONBLOCK`, FIFOs don't hang the hook); writes use a random temp
  file + `os.replace`; a directory at the record path is ⛔ never deleted recursively. An agent_type that isn't a registered expert (or an
  unreadable registry) also erases the record. Re-record errors block pre-agent; pre-bash / pre-write log to errors.log and continue.
- Remaining hole: a sub-agent running a script file outside the repo to edit the record (to be fixed by an identity source sessions can't
  change; domain sessions are also backstopped by landed-diff checks).

## agy hook input

agy hook input has no `agent_type` (camelCase: `conversationId` / `toolCall` / `workspacePaths` / `fullyIdle`); identity is read by
`agyhooks.inspect_agy_process` from the parent `agy` process argv (`--agent X`, `-p`). Measured with agy 1.5.18 (with `ANTIGRAVITY_*` /
`CLAUDE*` env stripped): bare `agy -p` writing `src/gideon/_probe_never_created.py` via `write_file` -> blocked by "main session only
coordinates"; `agy -p --agent gideon-dev` writing without reading rules -> blocked by the rules write gate (so identity was recognized);
neither file exists. Expert cards without `tools: [...]` in frontmatter leave `--agent` sessions without `write_file` (`unknown tool`), so
`gen._agy_tools` generates the tool list explicitly.

Inputs seen by an out-of-repo probe: `write_file` = `{Path, Content, Overwrite}`, `edit_file` = `{Path, Target, Replacement}`,
`read_file` = `{Path[, StartLine, EndLine]}`, `run_command` = `{CommandLine, WaitMsBeforeAsync, toolSummary}` (no working-dir argument in
-p mode; interactive `Cwd` is used as the base), values without extra quotes; Stop carries `fullyIdle` / `transcriptPath`
(`brain/<session>/.system_generated/logs/transcript_full.jsonl`). `-p` takes a value: `agy -p --agent X "…"` fails with rc 2.
Agents whose card lists `tools: [read_file, run_command]` also get agy's built-in `send_message` / `call_mcp_tool` / `list_resources` /
`read_resource` / `manage_task`. Resulting decisions: identity from real argv (not `ps` text), unrecognized write targets blocked,
agy sessions don't inherit Claude's interactive privileges, the browser close-out gate reads agy's own transcript.

- Matcher `.*` catches every tool (`update_steps` / `manage_task` too) -> PreToolUse catches all; `agyhooks.PASS_TOOLS` (tools actually seen
  in real transcripts + the `-p` self-reported table; `manage_task` only status / kill / list) and `browser_*` pass, the rest are blocked;
  argv parsing that stops at an unknown argument or has trailing words -> headless (no interactive privileges). `agy -p` exports
  `ANTIGRAVITY_CONVERSATION_ID` / `ANTIGRAVITY_AGENT=1` to children; when nested in Claude both session variables exist (and vice versa),
  so `agyproc.session_from_env` takes the nearest one in the process chain.
- `invoke_subagent` (`TypeName/Role/Prompt`): sub-agent tool calls still reach the hook; `conversationId` is the sub-agent's own new id,
  input keys identical to the main session (no subagent / parent fields), same parent `agy` process; the only parent hint is
  `sender=<parent id>` in the first system message of the sub-agent transcript (under `~/.gemini`, writable by the session's shell, not a
  credential). => Sub-agents can't be told apart: `mainsession.is_interactive_main` is always False for agy; identity (`--agent`) follows the
  parent, consistent with Claude. Relative `Path` of write tools resolves against the workspace.
- `manage_subagents`: `Action` is only `list` (read-only), `kill` (side effect, requires `ConversationIds`) or `kill_all` (side effect).
  `agyhooks.classify_manage_subagents` classifies `read` / `side_effect`; missing / unknown actions and `kill` without `ConversationIds` fail closed.
