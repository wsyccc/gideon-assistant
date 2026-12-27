"""A subagent hands back while it still owns background tasks / subagents → wind them up first (pure functions).
bl-ca444dc9 took over maintenance from dev-harness (a836e90a), criteria unchanged; manual: docs/design/claude-checks.md.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable, Mapping

from . import judge, stopjudge

__all__ = [
    "HOOK_NAME", "SUBAGENT_WAIT_TIMEOUT_MS", "WHY_SA_SETTLED", "WHY_SA_UNREPORTED", "WHY_SA_WAIVED",
    "WHY_SA_IN_FLIGHT", "WHY_SA_UNATTRIBUTED", "WHY_SA_NOT_MINE", "WHY_SA_AGENTS_LEFT", "QUIET_WHYS",
    "NOISY_ALLOW_WHYS", "AGENT_TASK_TYPE", "is_agent_task",
    "RELEASE_CMD", "TERMINATE_STACK_CMD", "self_agent_id", "own_tasks",
    "transcript_commands", "unreleased_hold", "deny_message", "decide_subagent_stop",
]

HOOK_NAME = "require-subagent-bg-settled"

#: How long (ms) a subagent waits in the foreground **at most once** before handing back. The owner wants "no progress → hand back", ⛔ do not raise to the Bash foreground cap
#: (`stopjudge.WAIT_TIMEOUT_MS`): the subagent's parent session is waiting for it, and what is not done after one 5-minute wait should be handed back as a blocker.
SUBAGENT_WAIT_TIMEOUT_MS = 300000

ALLOW = judge.ALLOW
DENY = judge.DENY
Decision = judge.Decision

WHY_SA_SETTLED = "subagent-nothing-in-flight"
WHY_SA_UNREPORTED = "subagent-tasks-unreported"
WHY_SA_WAIVED = "subagent-waived"
WHY_SA_IN_FLIGHT = "subagent-bg-in-flight"
WHY_SA_UNATTRIBUTED = "subagent-tasks-unattributed"
WHY_SA_NOT_MINE = "subagent-only-others-tasks"
WHY_SA_AGENTS_LEFT = "subagent-only-agent-tasks-left-again"

#: Silent allowlist (same pattern as judge / stopjudge: a new tier that is not registered here speaks by default).
QUIET_WHYS = frozenset({WHY_SA_SETTLED})
NOISY_ALLOW_WHYS = frozenset({WHY_SA_UNREPORTED, WHY_SA_WAIVED, WHY_SA_UNATTRIBUTED, WHY_SA_NOT_MINE,
                              WHY_SA_AGENTS_LEFT})

#: `type` of an Agent task in the registry (verbatim from CLI 2.1.325 V-gate: `{id, type: "subagent", status, description, agent_type}`;
#: same shape since 2.1.318, see module header). ⛔ Do not guess by the look of the id: nothing will tell you if background shell and agent id shapes change.
AGENT_TASK_TYPE = "subagent"


def is_agent_task(t) -> bool:
    """Is this registry item an Agent task (runs inside the harness process, has no pid; it runs to completion after hand-back and the result goes to the main session)."""
    return str(getattr(t, "type", "") or "").strip().lower() == AGENT_TASK_TYPE

#: Transcript file name `agent-<agent_id>.jsonl` (second source when the payload lacks `agent_id`).
_TRANSCRIPT_AGENT_RE = re.compile(r"(?:^|/)agent-([A-Za-z0-9]+)\.jsonl$")

def self_agent_id(payload: Any) -> str:
    """Own id of the subagent handing back: payload `agent_id`, else taken from the file name of `agent_transcript_path`."""
    p = payload if isinstance(payload, Mapping) else {}
    aid = str(p.get("agent_id") or "").strip()
    if aid:
        return aid
    m = _TRANSCRIPT_AGENT_RE.search(str(p.get("agent_transcript_path") or ""))
    return m.group(1) if m else ""


def own_tasks(running: list, *, self_id: str, mentioned_ids: Any) -> tuple:
    """Unfinished registry tasks → (its own, not its own, undeterminable).

    · the item with id = own agent_id → dropped (2.1.318 lists the handing-back subagent itself as a running `subagent`);
    · `mentioned_ids is None` (transcript unreadable) → everything else is "undeterminable";
    · otherwise id in `mentioned_ids` (= appears in its own transcript) → its own; not there → not its own (parent session's / sibling agent's).
      Leftovers whose id shows as `?` cannot be attributed → not its own (⛔ do not tell it to stop something of unclear ownership).
    """
    others = [t for t in running if not (self_id and t.id == self_id)]
    if mentioned_ids is None:
        return [], [], others
    seen = set(mentioned_ids)
    mine = [t for t in others if t.id != "?" and t.id in seen]
    foreign = [t for t in others if not (t.id != "?" and t.id in seen)]
    return mine, foreign, []


def _one_line(t) -> str:
    desc = ("「%s」" % t.description) if t.description else ""
    detail = (" `%s`" % t.detail[:120]) if t.detail else ""
    return "  · %s  [%s/%s]%s%s" % (t.id, t.type, t.status, desc, detail)


def _bg_wait_commands(ids) -> list:
    """The `bg-wait` sentence (only source `bgwait.command_for`), waiting the "wait only once" cap;
    if it cannot be loaded, degrade to the bare name, ⛔ the deny text must not raise."""
    max_s = SUBAGENT_WAIT_TIMEOUT_MS // 1000
    try:
        import bgwait
        return [bgwait.command_for(i, max_s) for i in ids]
    except Exception:
        return ["bg-wait %s --max-s %d" % (i, max_s) for i in ids]


def _agent_wait_commands(ids) -> list:
    """How to wait for an Agent task (`bgwait.command_for` default duration = the longest one Bash call can wait); degrade to the bare name if unavailable, ⛔ never raise."""
    try:
        import bgwait
        return [bgwait.command_for(i) for i in ids], bgwait.RC_STILL_RUNNING
    except Exception:
        return ["bg-wait %s --max-s 540" % i for i in ids], 3


def _agent_steps(agents: list, n: int, *, again: bool) -> list:
    """Text of the Agent task step (criteria in the module header, "Agent tasks"). `again` reaches here only while **background shells remain** (with only agents left it is already allowed)."""
    if again:
        return ["  %d. The %d subagents above **need no stopping** (⛔ no killtree, they have no pid): after stopping the background shells, hand back again and this gate allows Agent tasks; "
                "in your final hand-back message say which agents are still running, what each is doing, and that results will reach the main session as completion notices." % (n, len(agents))]
    cmds, again_rc = _agent_wait_commands([t.id for t in agents])
    return (["  %d. Subagents → **collect first, then hand back**: wait for each in the foreground (set the Bash timeout to %d; exit code %d = still running → run the same command again "
             "until 0; 0 = it finished, the output has its last words, and the completion notice will enter your context after this tool call):"
             % (n, stopjudge.WAIT_TIMEOUT_MS, again_rc)]
            + ["       %s" % c for c in cmds]
            + ["     Hand back only after collecting all and folding the results into what you hand back. ⛔ No killtree (Agent tasks run inside the harness process and have no pid of their own); "
               "⛔ do not stop a half-done agent just to hand back (that throws its work away, bk-xxxxxxxx).",
               "     If you really cannot wait → write the final message first: which agents are still running, what each is doing, and that results will reach the main session as completion notices; "
               "then hand back — on that second hand-back this gate allows Agent tasks (they run to completion afterwards, ⛔ they are not killed)."])


def deny_message(tasks: list, *, again: bool, mode: str = "") -> str:
    """Say what to do first, then why. `again` = already blocked once (`stop_hook_active`) → for background shells only "stop them all" remains.
    `mode` = `waitpath.MODE_*`: waiting is always `bg-wait` (bk-xxxxxxxx); `MODE_BGWAIT` (no `TaskStop` in the card's tools) →
    stop with the `killtree <pid>` it prints, never mention a tool that cannot be called (bk-xxxxxxxx); otherwise stop with `TaskStop`.
    Agent tasks (`is_agent_task`) are listed separately, with only a way to wait and none to stop (module header, "Agent tasks")."""
    agents = [t for t in tasks if is_agent_task(t)]
    tasks = [t for t in tasks if not is_agent_task(t)]
    ids = [t.id for t in tasks]
    bg_only = stopjudge.bg_only(mode)
    stop_all = ("first `%s` to see the processes it prints, then stop them with the `killtree <pid>` it gives" % " / ".join(
        "bg-wait %s --max-s 1" % i for i in ids)) if bg_only else "first %s, then %s" % (
        stopjudge.load_command(), " / ".join(stopjudge.stop_command(i) for i in ids))
    if agents and not tasks:
        lines = ["[%s] ⛔ Do not hand back yet: the subagents you dispatched are not collected — if you hand back now they run on, but their results bypass you and go straight to the main session, "
                 "and what you hand back lacks them." % HOOK_NAME]
    else:
        lines = ["[%s] ⛔ Do not hand back yet: your subagent still owns things not wound up, which the parent session **cannot see** "
                 "(your tasks are not in its background list); once you hand back they become orphans / or you are stuck waiting on them." % HOOK_NAME]
    if tasks:
        lines.append("Background tasks still running (%d):" % len(tasks))
        lines += [_one_line(t) for t in tasks]
    if agents:
        lines.append("Subagents still running (Agent tasks, %d; you dispatched them, results not collected):" % len(agents))
        lines += [_one_line(t) for t in agents]
    lines.append("Do this now (copy as is):")
    n = 1
    if tasks and again:
        lines.append("  %d. Already blocked once — **stop them all, wait no more**: %s" % (n, stop_all))
        n += 1
    elif tasks:
        lines.append("  %d. Long-lived ones (service / browser / watch / dev server, never end by themselves) → stop directly: %s" % (n, stop_all))
        n += 1
        lines.append("  %d. Ones that will end by themselves → **wait only this once** in the Bash foreground (set the Bash timeout to %d; ⛔ do not look for `TaskOutput`, "
                     "current Claude Code does not have it):" % (n, stopjudge.WAIT_TIMEOUT_MS))
        lines += ["       %s" % c for c in _bg_wait_commands(ids)]
        if bg_only:
            lines.append("     Still running → stop it with the `killtree <pid>` it prints, ⛔ no second wait.")
        else:
            lines.append("     Still running → stop it (as above: %s), ⛔ no second wait." % stop_all)
        n += 1
    if agents:
        lines += _agent_steps(agents, n, again=again)
        n += 1
    lines.append("  %d. Changed the worktree / switched branches → restore with `git apply -R <patch>` / `git checkout <original branch>` "
                 "(undo whatever you did)." % n)
    n += 1
    lines.append("  %d. In your final hand-back message state three things: how far you got, where you are stuck (paste the last error / timeout verbatim), "
                 "and what is left behind (processes / patches / branches). ⛔ Do not write \"done\" if it is not." % n)
    lines.append("If the launcher really needs to loosen this → the **launcher** sets env %s=1." % judge.WAIVER_ENV)
    return "\n".join(lines)


def decide_subagent_stop(*, payload: Any, waived: bool = False,
                         mentioned_ids: Any = None, wait_mode: str = "") -> Decision:
    """Verdict at SubagentStop time (pure function). `mentioned_ids` = which ids of unfinished registry tasks appear in its own transcript
    (transcript unreadable → None)."""
    p = payload if isinstance(payload, Mapping) else {}
    tasks_raw = p.get(stopjudge.TASKS_KEY)
    if not isinstance(tasks_raw, list):
        return Decision(ALLOW, WHY_SA_UNREPORTED,
                        "[%s] SubagentStop payload has no `%s` (older Claude Code?), cannot tell whether the subagent owns "
                        "running background tasks → allowed. That does not mean there are none." % (HOOK_NAME, stopjudge.TASKS_KEY))
    running, foreign, unknown = own_tasks(stopjudge.in_flight(tasks_raw), self_id=self_agent_id(p),
                                          mentioned_ids=mentioned_ids)
    if not running:
        if unknown:
            return Decision(ALLOW, WHY_SA_UNATTRIBUTED,
                            "[%s] ⚠ %d unfinished tasks in the list (%s), but the subagent's own transcript is unreadable, so which ones it started is unknown "
                            "(since 2.1.318 the list covers the whole session, parent's work included) → allowed, ⛔ not telling it to stop what may be someone else's."
                            % (HOOK_NAME, len(unknown), ", ".join(t.id for t in unknown)))
        if foreign:
            return Decision(ALLOW, WHY_SA_NOT_MINE,
                            "[%s] %d unfinished tasks remain in the list (%s), none started by this subagent (ids do not appear in its transcript; "
                            "the parent's / sibling agents' work is handled by their own gates) → allowed."
                            % (HOOK_NAME, len(foreign), ", ".join(t.id for t in foreign)))
        return Decision(ALLOW, WHY_SA_SETTLED, "")
    if waived:
        return Decision(ALLOW, WHY_SA_WAIVED,
                        "[%s] ⚠ subagent handing back still owns %d background tasks; the launcher set %s=1 → allowed (the launcher covers it)."
                        % (HOOK_NAME, len(running), judge.WAIVER_ENV))
    if p.get("stop_hook_active") and running and all(is_agent_task(t) for t in running):
        return Decision(ALLOW, WHY_SA_AGENTS_LEFT,
                        "[%s] ⚠ on its second hand-back the subagent still has %d Agent tasks running (%s) → allowed: Agent tasks run to completion after hand-back "
                        "and results reach the main session as completion notices (measured, CLI 2.1.325); ⛔ no more blocking, nor telling it to stop half-done work (bk-xxxxxxxx)."
                        % (HOOK_NAME, len(running), ", ".join(t.id for t in running)))
    return Decision(DENY, WHY_SA_IN_FLIGHT,
                    deny_message(running, again=bool(p.get("stop_hook_active")), mode=wait_mode))
