"""A headless session may not stop while background tasks are still unfinished (pure).
Taken over from dev-harness, rules unchanged; see docs/design/claude-checks.md.
"""
from __future__ import annotations

from typing import Any, Mapping, NamedTuple

from . import judge

__all__ = [
    "HOOK_NAME", "OWNER_RULING", "OWNER_RULING_DATE", "TASKS_KEY",
    "TERMINAL_STATUSES", "WAIT_TIMEOUT_MS", "ALLOW", "DENY", "BLOCK",
    "WHY_STOP_INTERACTIVE", "WHY_STOP_NOTHING_IN_FLIGHT", "WHY_STOP_TASKS_UNREPORTED",
    "WHY_STOP_WAIVED", "WHY_STOP_IN_FLIGHT", "QUIET_WHYS", "NOISY_ALLOW_WHYS",
    "Task", "in_flight", "stop_command", "load_command",
    "deny_message", "decide_stop", "wait_steps", "bg_wait_only_steps", "bg_only", "AGENTS_ONLY_WHY",
]

HOOK_NAME = "require-foreground-wait"

#: The owner ruling, verbatim. The single truth is `judge.OWNER_RULING` (PreToolUse texts quote it too);
#: this is just a re-export under the same name; docs may only point to it, not copy it.
OWNER_RULING = judge.OWNER_RULING
OWNER_RULING_DATE = judge.OWNER_RULING_DATE

#: Key of the harness's background task list in the Stop payload (Claude Code 2.1.267).
TASKS_KEY = "background_tasks"

#: Explicit end states. **Any status not listed counts as still running** (strict: an "unknown status" is unfinished,
#: do not let a default swallow it as "done"). Live tasks of 2.1.267 only show running / pending;
#: the end words come from the `<status>` enum of TaskOutput in the binary.
TERMINAL_STATUSES = frozenset({"completed", "failed", "killed", "stopped"})

#: Longest single foreground wait = the Bash foreground limit (shared with judge, no second literal).
WAIT_TIMEOUT_MS = judge.FOREGROUND_TIMEOUT_MS

ALLOW = judge.ALLOW
DENY = judge.DENY
#: Stop hook deny shape: one JSON line on stdout `{"decision": "block", "reason": …}` + exit 0
#: (same contract as `findings-subagent-settle.py::block`, CC 2.1.220+).
BLOCK = "block"

WHY_STOP_INTERACTIVE = "stop-interactive-entrypoint"
WHY_STOP_NOTHING_IN_FLIGHT = "stop-nothing-in-flight"
WHY_STOP_TASKS_UNREPORTED = "stop-tasks-unreported"
WHY_STOP_WAIVED = "stop-waived"
WHY_STOP_IN_FLIGHT = "stop-headless-in-flight"

#: Silent allowlist (same as judge: a new tier not registered here speaks by default).
QUIET_WHYS = frozenset({WHY_STOP_INTERACTIVE, WHY_STOP_NOTHING_IN_FLIGHT})
#: Allowed but speaking: cannot tell (no list) and deliberately relaxed by the launcher.
NOISY_ALLOW_WHYS = frozenset({WHY_STOP_TASKS_UNREPORTED, WHY_STOP_WAIVED})

Decision = judge.Decision


class Task(NamedTuple):
    id: str
    type: str
    status: str
    description: str
    detail: str      #: shell command / subagent agent_type / whatever identifier other types give


def _s(v: Any) -> str:
    return "" if v is None else str(v)


def in_flight(tasks: Any) -> list[Task]:
    """Tasks in the list **not in an end state**. Not a list → empty (caller treats it as unreported).

    Every item is normalised strictly: items missing id/status are kept (shown as `?`),
    done only if status is literally in `TERMINAL_STATUSES`.
    """
    if not isinstance(tasks, list):
        return []
    out: list[Task] = []
    for t in tasks:
        if not isinstance(t, Mapping):
            out.append(Task("?", "?", "?", "", repr(t)[:80]))
            continue
        status = _s(t.get("status")).strip().lower() or "?"
        if status in TERMINAL_STATUSES:
            continue
        detail = _s(t.get("command") or t.get("agent_type") or t.get("tool")
                    or t.get("server") or t.get("name"))
        out.append(Task(_s(t.get("id")).strip() or "?", _s(t.get("type")).strip() or "?",
                        status, _s(t.get("description")).strip(), detail.strip()))
    return out


def load_command() -> str:
    """`TaskStop` is a deferred tool and must be loaded into context first (`TaskOutput` no longer exists, only stopping needs loading)."""
    return 'ToolSearch(query="select:TaskStop")'


def stop_command(task_id: str) -> str:
    return 'TaskStop(task_id="%s")' % task_id


def _one_line(t: Task) -> str:
    desc = ("\"%s\"" % t.description) if t.description else ""
    detail = (" `%s`" % t.detail[:120]) if t.detail else ""
    return "  · %s  [%s/%s]%s%s" % (t.id, t.type, t.status, desc, detail)


def bg_only(mode: str) -> bool:
    """A session whose card tools lack `TaskStop` (stop by killtree only); mode computed from the card by `waitpath.resolve`."""
    return mode == "bg-wait"


def wait_steps(ids, *, restricted: bool) -> str:
    """The "wait in the foreground until done" step — `bg-wait` in every mode (the current CLI has no `TaskOutput`, see module header).
    Shared by the three gates; the only source of the command shape is `bgwait.command_for` (lib is on sys.path).
    `restricted` = `waitpath.MODE_BGWAIT` (card limits tools, no `TaskStop`): only changes the opening "why just this one"."""
    try:
        import bgwait
        cmds, again = [bgwait.command_for(i) for i in ids], bgwait.RC_STILL_RUNNING
    except Exception:  # ⛔ an import failure must not make the deny text raise (raise = shell fails open = allow); fall back to the bare name
        cmds, again = ["bg-wait %s" % i for i in ids], 3
    why = ("Your session's card tools have **no** `TaskStop` — the command below only needs Bash, copy it as is" if restricted else
           "Bash only, copy as is; ⛔ do not look for `TaskOutput` — current Claude Code no longer has that tool (absent from the tool list since 2.1.286)")
    return (
        "Sanctioned path (%s):\n"
        "  1. Wait in the foreground in Bash until done (set the Bash timeout to %d; exit code %d = still running, **run the same command again** until exit 0):\n%s\n"
        % (why, WAIT_TIMEOUT_MS, again, "\n".join("     %s" % c for c in cmds)))


def bg_wait_only_steps(ids) -> str:
    """Sanctioned path for `waitpath.MODE_BGWAIT`: a session with **no** `TaskStop` in its card tools only sees what it can actually call."""
    return wait_steps(ids, restricted=True)


#: The "why you may not stop" sentence when **only background Agent tasks remain** (CLI 2.1.332, isolated config dir,
#: no hooks): a headless main session started a background Agent and finished at once → the process **did not exit**, waited for
#: the agent (meta `finished: true`) and ran another turn on the completion notice. ⇒ "killed when the process exits" does **not**
#: hold for Agent tasks; the reason not to stop is the owner ruling + that turn comes after this turn's delivery. ⛔ Verdict unchanged.
AGENTS_ONLY_WHY = ("These are all background Agent tasks: the current CLI does not kill them when the turn ends (it waits and runs another turn on the "
                   "completion notice) — but that turn comes **after** your delivery for this turn, so their results bypass your wrap-up.")


def _all_agent_tasks(tasks) -> bool:
    """Are all unfinished tasks Agent tasks? Uses `subagentstop.is_agent_task` (deferred import: it imports this module in turn).
    ⛔ Never raises: cannot tell = "not all" (= the original sentence about shells being killed)."""
    try:
        from .subagentstop import is_agent_task
        return bool(tasks) and all(is_agent_task(t) for t in tasks)
    except Exception:
        return False


def deny_message(tasks: list[Task], mode: str = "") -> str:
    """Name each running task id + a copy-ready command to wait in the foreground. **What to do first, why second.**

    `mode` = `waitpath.MODE_*` (computed per session by the shell wrapper): always wait with `bg-wait`; `MODE_BGWAIT` stops only with
    the `killtree <pid>` that bg-wait prints, others also get `TaskStop`."""
    ids = [t.id for t in tasks]
    why = AGENTS_ONLY_WHY if _all_agent_tasks(tasks) else (
        "The process exits as soon as the turn ends and they are killed with it — this has happened: a long pre-push run was "
        "silently moved to the background by the harness, the agent wrote \"I'll be re-invoked\" and stopped, "
        "and the process exit killed the push, so the commits never got pushed.")
    head = (
        "[%s] ⛔ You cannot end this turn like this: in a headless session (claude -p, nobody is waiting on it) "
        "%d background task(s) registered by the harness are still running:\n%s\n%s\n"
        "Owner ruling (%s): \"%s\"\n"
        % (HOOK_NAME, len(tasks), "\n".join(_one_line(t) for t in tasks), why, OWNER_RULING_DATE, OWNER_RULING))
    after = ("  2. Wrap up only **after** you have the result (push / open PR / flip state all come after it); "
             "if you cannot get it, say \"this step is not done\" in the delivery, ⛔ do not write \"completed\".\n")
    if bg_only(mode):
        steps = (bg_wait_only_steps(ids) + after
                 + "  · Should not wait longer (pointless now) → stop it with the `killtree <pid>` that bg-wait prints, "
                   "and state in the delivery that it did not finish.\n")
    else:
        steps = (
            wait_steps(ids, restricted=False) + after
            + "  · Should not wait longer (pointless now) → first %s, then %s (a background shell also works with the `killtree <pid>` bg-wait prints), "
              "and state in the delivery that it did not finish.\n"
            % (load_command(), " / ".join(stop_command(i) for i in ids)))
    return (
        head + steps
        + "  · Next time you start long work: log output, write a DONE line at the end, wait in the foreground with `until grep -q DONE <log>; do sleep 30; done` "
          "(Bash timeout %d, send again if not done), never yield waiting for a background notice.\n"
          "If the launcher really needs it relaxed → the **launcher** sets env %s=1 (an export inside the session does not affect this gate)."
        % (WAIT_TIMEOUT_MS, judge.WAIVER_ENV))


def decide_stop(*, entrypoint: Any, payload: Any, waived: bool = False, wait_mode: str = "") -> Decision:
    """Verdict at Stop time. Pure: reads no env or disk, ignores `stop_hook_active` (see header note).

    `wait_mode` = `waitpath.MODE_*`, only affects which path is offered when blocking (computed by the wrapper with `waitpath.resolve`; not given =
    unknown, offer both)."""
    if not judge.is_headless(entrypoint):
        return Decision(ALLOW, WHY_STOP_INTERACTIVE, "")
    tasks_raw = payload.get(TASKS_KEY) if isinstance(payload, Mapping) else None
    if not isinstance(tasks_raw, list):
        return Decision(ALLOW, WHY_STOP_TASKS_UNREPORTED,
                        "[%s] no `%s` in the Stop payload (older Claude Code / other event shape), "
                        "cannot tell whether background tasks are running → allowed. That does not mean there are none; upgrade to ≥2.1.267 to confirm."
                        % (HOOK_NAME, TASKS_KEY))
    running = in_flight(tasks_raw)
    if not running:
        return Decision(ALLOW, WHY_STOP_NOTHING_IN_FLIGHT, "")
    if waived:
        return Decision(ALLOW, WHY_STOP_WAIVED,
                        "[%s] ⚠ headless turn ends with %d background task(s) still running (%s), "
                        "launcher set %s=1 → allowed; they are killed when the process exits, the launcher handles it."
                        % (HOOK_NAME, len(running), ", ".join(t.id for t in running),
                           judge.WAIVER_ENV))
    return Decision(DENY, WHY_STOP_IN_FLIGHT, deny_message(running, wait_mode))
