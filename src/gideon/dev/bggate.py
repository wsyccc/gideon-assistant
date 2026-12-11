"""Background-work gate for unattended sessions (aligned with a sibling harness's require-sync-agent-dispatch / require-foreground-wait).

Pure-function rules; hook IO lives in `hooks.py` (events `pre-agent` / `pre-bash` / `stop`). Docs `docs/design/headless-gate.md`.

Incidents (measured in the sibling harness; do not change the numbers the rules rest on):
- In headless mode (`claude -p`, which is what dispatch starts) the process exits at end_turn, and background agents
  get about 600s of grace before being killed (588/596/596/599/602s); Agent's `run_in_background` **defaults to
  background** (flipped in 2.1.195) -> "dispatch an agent, then wrap up" loses the work.
- A foreground command that exceeds its timeout is **silently moved to the background** by the harness, leaving no
  trace in `tool_input`; only the Stop payload's `background_tasks` shows it (the harness's own registry, measured on
  2.1.302: each item {id, type, status, description, command?/agent_type?/server?/tool?/name?}).

Rules:
1. PreToolUse: headless + background Agent -> **block** (right path: explicit `"run_in_background": false`, wait synchronously).
   headless + `Monitor` / background Bash -> **allow but speak up** (additionalContext so the agent sees it): owner
   ruling "allowed, but once something runs in the background you must wait for it in the foreground within the same
   turn; the gate moves to Stop time"; Monitor is also the legitimate way to wait for a condition in headless mode
   (a leading long sleep is banned by the harness).
2. Stop: headless + **non-terminal** tasks in the registry -> block (`{"decision":"block"}`), naming task ids and the foreground-wait path.
   `stop_hook_active` is not exempt (Claude Code has its own consecutive-block cap `CLAUDE_CODE_STOP_HOOK_BLOCK_CAP ?? 8`).
- Not headless (interactive) -> always pass silently. Unknown entrypoint -> pass (can't prove headless, don't block).
- Escape hatch `GIDEON_ALLOW_BACKGROUND=1` is honoured only when set by the **launcher** (hooks inherit the claude
  process env; an in-session export cannot reach it).
- Difference from the sibling harness: 2.1.302 removed the `TaskOutput` tool (the binary says "the TaskOutput tool was
  removed"), so that harness's suggested path doesn't work here -> the right path is foreground Bash polling (not
  starting with sleep) / Read the output file / `TaskStop`.
"""
from __future__ import annotations

from typing import Any, Mapping, NamedTuple

AGENT_TOOLS = frozenset({"Agent", "Task"})        # Task = legacy name
MONITOR_TOOL = "Monitor"
BASH_TOOL = "Bash"
HEADLESS_ENTRYPOINTS = frozenset({"sdk-cli"})     # claude -p -> sdk-cli; interactive TUI -> cli (measured in both harnesses)
WAIVER_ENV = "GIDEON_ALLOW_BACKGROUND"
BG_KEY = "run_in_background"
TASKS_KEY = "background_tasks"
FOREGROUND_TIMEOUT_MS = 600000
GRACE_SECONDS = 600
#: Explicit terminal states; any status not listed counts as still running (fail-closed).
TERMINAL_STATUSES = frozenset({"completed", "failed", "killed", "stopped"})
OWNER_RULING = "Allowed — but once something runs in the background you must wait for it in the foreground within the same turn. And: the gate moves to Stop time."

ALLOW, DENY, NOTE = "allow", "deny", "note"        # NOTE = allow but speak up
_TRUTHY = frozenset({"true", "1", "yes", "on"})


class Decision(NamedTuple):
    action: str
    why: str
    message: str


class Task(NamedTuple):
    id: str
    type: str
    status: str
    description: str
    detail: str


def is_headless(entrypoint: Any) -> bool:
    return str(entrypoint or "").strip() in HEADLESS_ENTRYPOINTS


def is_waived(env_value: Any) -> bool:
    return str(env_value or "").strip() not in ("", "0", "false", "False")


def agent_is_background(tool_input: Any) -> bool:
    """Only an explicit False counts as synchronous: the default (key missing / None) is background; unreadable input also counts as background (the right path costs nothing)."""
    if not isinstance(tool_input, Mapping):
        return True
    return tool_input.get(BG_KEY) is not False


def bash_is_background(tool_input: Any) -> bool:
    """Opposite of Agent's default: Bash defaults to foreground; only an explicit truthy value counts (incl. "true" / 1)."""
    if not isinstance(tool_input, Mapping):
        return False
    v = tool_input.get(BG_KEY)
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() in _TRUTHY
    if isinstance(v, int):
        return v != 0
    return False


def _what(ti: Any) -> str:
    ti = ti if isinstance(ti, Mapping) else {}
    return str(ti.get("description") or ti.get("subagent_type") or ti.get("command") or "this call"
               ).strip().replace("\n", " ")[:80]


_WHY = ("Why: a headless session (claude -p / dispatch) exits as soon as the turn ends; nobody wakes you up on \"background done\", "
        f"background work is killed after about {GRACE_SECONDS}s, and half-done work sits unattended in the worktree.\n")


def poll_command(cond: str = "<condition that detects completion>") -> str:
    return f'Bash(command="for i in $(seq 1 55); do {cond} && break; sleep 10; done", timeout={FOREGROUND_TIMEOUT_MS})'


def agent_deny_message(ti: Any) -> str:
    return (f"⛔ Gideon background work gate: headless sessions may not hand work to a background Agent: {_what(ti)}\n" + _WHY
            + f'Right path: add "{BG_KEY}": false explicitly to the Agent input, wait for it synchronously, then continue (for parallel work, do them one by one).\n'
            + f"If the launcher genuinely needs background work -> the launcher sets env {WAIVER_ENV}=1 (an in-session export does not affect this gate).")


def note_message(tool: str, ti: Any) -> str:
    head = ("`Monitor`" if tool == MONITOR_TOOL else f"Bash with `{BG_KEY}: true`")
    return (f"⚠ Gideon background work gate: headless session started {head}: {_what(ti)} (allowed)\n" + _WHY
            + f"Owner ruling: \"{OWNER_RULING}\" — if it is still running when the turn ends, the Stop gate will not let you stop.\n"
            + f"So wait for it in the foreground within the same turn: {poll_command()} (send another if not done; "
            + "never start with sleep, the harness blocks that), or Read its output file; if you should stop waiting, TaskStop it. "
            + "Wrap up only after you have the result; never end_turn expecting someone to wake you.")


def decide_pre(*, tool_name: Any, tool_input: Any, entrypoint: Any, waived: bool = False) -> Decision:
    """PreToolUse verdict. Order: unwatched tool / interactive / foreground-synchronous -> silent; escape hatch -> allow
    with a note; Monitor, background Bash -> allow with a note; background Agent -> block."""
    name = str(tool_name or "")
    if name not in AGENT_TOOLS and name not in (MONITOR_TOOL, BASH_TOOL):
        return Decision(ALLOW, "not-watched", "")
    if not is_headless(entrypoint):
        return Decision(ALLOW, "interactive", "")
    if name == BASH_TOOL and not bash_is_background(tool_input):
        return Decision(ALLOW, "foreground", "")
    if name in AGENT_TOOLS and not agent_is_background(tool_input):
        return Decision(ALLOW, "synchronous", "")
    if waived:
        return Decision(NOTE, "waived", f"⚠ Gideon background work gate: {WAIVER_ENV}=1 is set, allowing background {name}; "
                                        "the process still exits at end of turn and background work still gets killed — the launcher owns that.")
    if name in AGENT_TOOLS:
        return Decision(DENY, "headless-background-agent", agent_deny_message(tool_input))
    return Decision(NOTE, "headless-monitor" if name == MONITOR_TOOL else "headless-background-bash",
                    note_message(name, tool_input))


def in_flight(tasks: Any) -> list[Task]:
    """Non-terminal tasks in the registry; items with missing fields are kept (counted as running)."""
    if not isinstance(tasks, list):
        return []
    out: list[Task] = []
    for t in tasks:
        if not isinstance(t, Mapping):
            out.append(Task("?", "?", "?", "", repr(t)[:80]))
            continue
        status = str(t.get("status") or "").strip().lower() or "?"
        if status in TERMINAL_STATUSES:
            continue
        detail = str(t.get("command") or t.get("agent_type") or t.get("tool") or t.get("server")
                     or t.get("name") or "").strip()
        out.append(Task(str(t.get("id") or "").strip() or "?", str(t.get("type") or "").strip() or "?",
                        status, str(t.get("description") or "").strip(), detail))
    return out


def stop_message(tasks: list[Task]) -> str:
    lines = [f"  · {t.id} [{t.type}/{t.status}]" + (f" \"{t.description[:80]}\"" if t.description else "")
             + (f" `{t.detail[:120]}`" if t.detail else "") for t in tasks]
    stops = " / ".join(f'TaskStop(task_id="{t.id}")' for t in tasks)
    return "\n".join([
        f"⛔ Gideon background work gate: headless session still has {len(tasks)} background task(s) running; you cannot end this turn yet:",
        *lines,
        _WHY.rstrip(),
        f"Owner ruling: \"{OWNER_RULING}\"",
        "Right path (Claude Code 2.1.302 has no TaskOutput anymore):",
        f"  1. Wait in the foreground: {poll_command()} (at most {FOREGROUND_TIMEOUT_MS} ms each, send another if not done; the condition can be "
        "an end marker in the output file / the target file appearing; never start with sleep); completion notices arrive after the next tool result.",
        "  2. Wrap up only after you have the result (push / backlog done / relay done all come after it); if you can't wait it out, say honestly \"this step is not finished\".",
        f"  · Should stop waiting -> {stops}, and state in the delivery that it did not finish.",
        f"  · Next time: Agent with explicit \"{BG_KEY}\": false; run slow commands in the foreground with Bash timeout {FOREGROUND_TIMEOUT_MS}.",
        f"If the launcher genuinely needs to relax this -> the launcher sets env {WAIVER_ENV}=1.",
    ])


def decide_stop(*, entrypoint: Any, payload: Any, waived: bool = False) -> Decision:
    """Stop verdict. Ignores stop_hook_active (see module docstring)."""
    if not is_headless(entrypoint):
        return Decision(ALLOW, "interactive", "")
    raw = payload.get(TASKS_KEY) if isinstance(payload, Mapping) else None
    if not isinstance(raw, list):
        return Decision(NOTE, "tasks-unreported",
                        f"Gideon background work gate: Stop input has no `{TASKS_KEY}` (old Claude Code?), cannot tell whether background tasks exist -> allow.")
    running = in_flight(raw)
    if not running:
        return Decision(ALLOW, "nothing-in-flight", "")
    if waived:
        return Decision(NOTE, "waived", f"Gideon background work gate: {len(running)} background task(s) still running, {WAIVER_ENV}=1 -> allow.")
    return Decision(DENY, "headless-in-flight", stop_message(running))
