# System bot: fix session

**Fix session** (`fixsession.py` + `egotool.py`): replying "修" (fix) in a system thread no longer just files a backlog item. The bot first acks ("I'll look into it and fix it myself"), then starts a session through the runner with the same tool level as the main session (chain claude→codex, `tools=device` = full tools, no approval prompts): ssh to every machine, `bin/gideon-dev backlog|dispatch`, and the ego browser via `python -m feishu_bot.egotool '<steps JSON>'` (tunnels to the dedicated ego on friday; one tab per call, always closed afterwards; the tab patrol `cdp.patrol` runs first; logs go to stderr). `fixsession.parse` validates the result into four states:

- `fixed` (must carry read-back evidence) → three-part reply, recorded in `fixes.json`;
- `need_alex` (login / spending money / public exposure / vehicle control) → reply with the one thing the owner must do, no backlog item;
- `need_code` / not fixed / session crashed → fall back to the original flow: code files a backlog item and dispatches gideon-dev (the item notes carry the session's conclusion).

Guardrails live in the prompt; the hard gates remain the dead-command gate and the executor. Code-directory changes still go to gideon-dev. Registered in `agent_uses.toml fix-session` and `browser_uses.toml fix-session-ego`. The Lark developer console must be logged in once by the owner in friday's ego.

Verified on server: `fixsession.fix` ran through the runner (Claude) against a harmless blocker ("a /tmp flag file is off, should be on"); the session changed it, read it back and returned `fixed` with evidence. Not yet verified: a real human "修" in a Lark thread, real clicks in the Lark console via friday's ego.

## What changes later / failure handling

- The dispatcher also starts fix sessions: when a dispatched session is blocked on something the main session could do, `dispatch.default_fixer` calls `fix(..., intro=FIX_INTRO)` (replacing the "owner replied 修" opener); the dispatcher consumes the four states (`dispatch-selfheal.md`, SESSION row).
- Later: add the Mac ego (Lark console already logged in) as a second browser.
- Failures: session crash / all three tiers fail / invalid output → code falls back to a backlog item for gideon-dev, and the thread says plainly that it did not work. Unclear results are recorded as unresolved; side effects are never re-run. ego unreachable → egotool returns an error JSON and the session reports need_alex (login).
- Build vs. buy: the main session's capability is the Claude Code tool set, and the runner's device tier already provides the same tools, so no separate agent framework.
