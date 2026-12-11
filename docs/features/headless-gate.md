+++
id = "headless-gate"
title = "Background-work gate for unattended sessions"
summary = "In headless sessions (claude -p / dispatch) background Agents are blocked while Monitor / background Bash with output are allowed; Stop is blocked while registered background tasks haven't finished. Interactive sessions are unaffected."
expert = "gideon-dev"
paths = ["src/gideon/dev/bggate.py", "src/gideon/dev/egogate.py"]
design = ["docs/design/headless-gate.md", "docs/dev/agents.md"]
tests = ["tests/test_bggate.py", "tests/test_egogate.py"]
+++
- All criteria are pure functions in `bggate.py`; IO lives in `hooks.py`: `pre-agent` (Agent|Task|Monitor), the end of `pre-bash`, `stop` (Stop).
- headless = env `CLAUDE_CODE_ENTRYPOINT == sdk-cli`; unrecognized -> allowed. The escape hatch `GIDEON_ALLOW_BACKGROUND=1` is set only by the launcher.
- Agent defaults to background; only an explicit `run_in_background: false` is synchronous; Bash is the opposite, only an explicit true counts.
- Stop reads the harness's `background_tasks`; any status not in the terminal set counts as still running; `stop_hook_active` grants no exemption.
- 2.1.302 has no TaskOutput: the correct path is foreground Bash polling (not starting with sleep) / Read of the output file / TaskStop.
- Browser TaskSpace close-out gate (`egogate.py`): on Stop it blocks only spaces opened / claimed by **this session** (transcript + sub-agents) and still owned by the agent; other sessions' / the dev harness's are not blocked; merely looking at one by number isn't a claim; remote ssh / named instances don't count; not installed / unreadable -> allowed; applies to interactive sessions too.
