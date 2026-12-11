+++
id = "agy-hooks"
title = "Antigravity (agy) hooks and expert-card adapter"
summary = ".agents/hooks.json wires the full SessionStart/PreToolUse/PostToolUse/Stop gate set, gen.py also generates .agents/agents/gideon-*.md, and --agent / headless are identified from the parent process argv, which cannot be forged."
expert = "gideon-dev"
paths = ["src/gideon/dev/agyhooks.py", "src/gideon/dev/agyproc.py", ".agents/hooks.json", ".agents/agents/**"]
design = ["docs/design/agent-gate-parity.md", "docs/design/agent-hook-inputs.md", "docs/dev/agents.md"]
tests = ["tests/test_agy_hooks.py"]
+++
- The hook entry point is still `EVENTS` in `hooks.py` (`agy-session-start` / `agy-pre` / `agy-post` / `agy-stop`); all logic reuses `hooks.py` / `bggate.py` / `egogate.py` / `denyledger.py`. No separate rule copy on the agy side.
- Identity (`agyproc.inspect_agy_process`): reads the **real argv** of the nearest `agy` ancestor (macOS `KERN_PROCARGS2` / Linux `/proc/<pid>/cmdline`; ⛔ never guessed from `ps` text), parsed with Go flag rules (`parse_agy_argv`: stop at the first positional, `-p` takes a value; stopping on an unknown flag or leaving unparsed words → headless). `--agent <id>` → `agent_type`, none → bare main session; `-p/--print/--prompt` or `GIDEON_AGY_HEADLESS=1` → headless. agy sessions never get `mainsession` privileges (subagent hook input has the same shape and parent as the main session, so they cannot be told apart; ⛔ `CLAUDE_CODE_ENTRYPOINT` is ignored too). Recognized as agy but argv unreadable → strictest (main session + headless). Relative `Path` in read / write tools resolves against the workspace (pre / post share `_abs_target`).
- PreToolUse matcher `.*`: write/command tools in `TOOL_MAP` go through the gates, `PASS_TOOLS`/`browser_*` pass, `manage_subagents` is judged per action (`Action=list` read-only; `kill` (with `ConversationIds`) / `kill_all` side-effecting; unknown/missing args fail closed). All other tools and unknown argument keys are blocked; `run_command` uses `Cwd` as base; content is not unquoted.
- The Stop ego wrap-up gate reads agy's own transcript format via `agy_session_claims` (`PLANNER_RESPONSE.tool_calls` + in-order `GENERIC` results, `status: ERROR` = did not run); subagent transcripts are not read.
- Receipts and claims: `post-read` records full reads in `.rules-gate/<conversationId>.json` (reads with `StartLine/EndLine/ByteOffset` are not recorded); the session id for `commitgate` / `cli` comes from `agyproc.session_from_env` (both Claude and agy variables set = nested; take the one nearest in the process chain); reading `.agents/agents/<id>.md` counts as reading `.claude/agents/<id>.md`.
- `.agents/` and `.agents/agents/` are included in `devmode.GATE_DIRS` / `GENERATED_DIRS` and `hooks.CODE_DIRS`, so domain experts cannot bypass the gates.
