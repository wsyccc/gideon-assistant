# -*- coding: utf-8 -*-
"""Criteria for dispatching background Agent / Monitor / background Bash in a headless session (pure functions, zero IO).
bl-ca444dc9 took over maintenance from dev-harness (a836e90a), criteria unchanged; manual: docs/design/claude-checks.md.
"""
from __future__ import annotations

from typing import Any, Mapping, NamedTuple

__all__ = [
    "AGENT_TOOL", "MONITOR_TOOL", "BASH_TOOL", "WATCHED_TOOLS",
    "HEADLESS_ENTRYPOINTS", "GRACE_SECONDS", "WAIVER_ENV", "OWNER_RULING", "OWNER_RULING_DATE",
    "ALLOW", "DENY", "WHY_NOT_WATCHED_TOOL", "WHY_INTERACTIVE", "WHY_SYNCHRONOUS",
    "WHY_FOREGROUND", "WHY_WAIVED", "WHY_HEADLESS_BACKGROUND",
    "WHY_HEADLESS_MONITOR", "WHY_HEADLESS_BACKGROUND_BASH", "WHY_INPUT_UNREADABLE",
    "QUIET_WHYS", "Decision", "FOREGROUND_TIMEOUT_MS",
    "NOISY_ALLOW_WHYS", "SANCTIONED_PATH",
    "is_headless", "dispatch_is_background", "bash_is_background",
    "deny_message", "decide",
]

#: Tool names this gate watches (measured: PreToolUse matcher "Agent" does fire, payload carries tool_input).
AGENT_TOOL = "Agent"
#: `Monitor`'s contract is "run in the background, notify you when done" -> under headless it is **always** the work-losing shape,
#: regardless of arguments (there is no run_in_background-like switch to judge). That is what stranded a run once.
MONITOR_TOOL = "Monitor"
BASH_TOOL = "Bash"
WATCHED_TOOLS = (AGENT_TOOL, MONITOR_TOOL, BASH_TOOL)

#: Key name of the Bash background switch (same name as Agent's, but **different semantics and default**: Bash defaults to foreground,
#: so only **explicitly true** counts here, ⛔ do not copy `dispatch_is_background`'s "default means background").
BASH_BG_KEY = "run_in_background"

#: Foreground timeout (ms) in the sanctioned path. = the Bash tool's cap, also the number in the auto-task.md iron rule
#: ("if slow, raise the Bash `timeout`"). Shared by the text and the regression lock.
FOREGROUND_TIMEOUT_MS = 600000

#: Entrypoints where "nobody is waiting for this process". Measured: claude -p -> sdk-cli; interactive TUI -> cli.
#: Source = env var CLAUDE_CODE_ENTRYPOINT (hooks inherit the claude process's env),
#: same origin as the entrypoint field in the transcript (the V1 probe checked both sides).
HEADLESS_ENTRYPOINTS = frozenset({"sdk-cli"})

#: How long (s) a background agent survives after end_turn. Measured median, see module header note (1). Text only, not part of the verdict.
GRACE_SECONDS = 600

#: Escape hatch (only the launcher can set it, see header note "limits of reach").
WAIVER_ENV = "ALLOW_BACKGROUND_AGENT"

#: The owner's ruling, given in person (bk-xxxxxxxx). Single source of truth is here: `stopjudge` and all docs
#: may only reference / generate it, ⛔ no second copy (a second truth will sooner or later disagree).
OWNER_RULING = "Allowed — but once something runs in the background you must wait for it in the foreground within the same turn. And: the gate moves to Stop time."
OWNER_RULING_DATE = "2026-09-09"
_OWNER_RULING = OWNER_RULING

ALLOW = "allow"
DENY = "deny"

WHY_NOT_WATCHED_TOOL = "not-watched-tool"
WHY_INTERACTIVE = "interactive-entrypoint"
WHY_SYNCHRONOUS = "synchronous-dispatch"
WHY_FOREGROUND = "foreground-bash"
WHY_WAIVED = "waived"
WHY_HEADLESS_BACKGROUND = "headless-background"
WHY_HEADLESS_MONITOR = "headless-monitor"
WHY_HEADLESS_BACKGROUND_BASH = "headless-background-bash"
WHY_INPUT_UNREADABLE = "headless-input-unreadable"
#: Verdicts that should say not a word. Written as a "silent allowlist" rather than a "speak denylist":
#: a new tier that is not registered here speaks by default (one more stderr line) instead of being silent.
#: ⚠ `WHY_HEADLESS_MONITOR` / `WHY_HEADLESS_BACKGROUND_BASH` are **deliberately not here**:
#:    they allow but must speak (see header note "why these two only speak and do not block").
QUIET_WHYS = frozenset({WHY_NOT_WATCHED_TOOL, WHY_INTERACTIVE, WHY_SYNCHRONOUS,
                        WHY_FOREGROUND})

#: That key / that value in the sanctioned path. Shared by the text and the regression lock; do not write the literals elsewhere.
SYNC_KEY = "run_in_background"
SYNC_VALUE = "false"

#: ★ "block ⇔ can offer a sanctioned path": only a string value (a measured working path, quoted verbatim in the block text) allows DENY;
#: None = no path to offer right now → always speak and allow. To upgrade to blocking, the only way is to have that path first, then fill it in here.
SANCTIONED_PATH: dict = {
    WHY_HEADLESS_BACKGROUND: '"%s": %s' % (SYNC_KEY, SYNC_VALUE),
    WHY_INPUT_UNREADABLE: '"%s": %s' % (SYNC_KEY, SYNC_VALUE),
    WHY_HEADLESS_MONITOR: None,
    WHY_HEADLESS_BACKGROUND_BASH: None,
}

#: Tiers that allow but speak (= the gate recognizes the stranding shape but cannot offer a path right now).
#: **Derived from `SANCTIONED_PATH`, no longer hand-written** (a second truth will sooner or later disagree); `WHY_WAIVED` is
#: the only manual member (it is not "no path" but "deliberately loosened by the launcher", so not in that table).
#: ⚠ `decide` judges "block or not" **from `SANCTIONED_PATH` only and no longer consumes this set** —— it is now a **derived view** for
#:    test reconciliation (disjoint from QUIET_WHYS) and outside readers; do not wire it back as a second criterion.
#: ⛔ Must be disjoint from `QUIET_WHYS`; `test_only_the_registered_quiet_legs_are_silent` watches it.
NOISY_ALLOW_WHYS = frozenset(
    {w for w, path in SANCTIONED_PATH.items() if path is None} | {WHY_WAIVED})


class Decision(NamedTuple):
    action: str      #: ALLOW / DENY
    why: str         #: one of the constants above
    message: str     #: text for the agent to read (silent legs are always "")


def is_headless(entrypoint: Any) -> bool:
    """Is anyone waiting behind this process. Unrecognized -> False (cannot prove headless, so do not block; see header note limits)."""
    return str(entrypoint or "").strip() in HEADLESS_ENTRYPOINTS


def dispatch_is_background(tool_input: Any) -> bool:
    """Will this dispatch become a background task.

    Contract: only an explicit False counts as synchronous. Default (key absent / None) is background since 2.1.195
    (762 None->async cases in the whole corpus, see header note (2)); treating default as synchronous = the gate goes blind on exactly the incident case
    —— not one of the incidents' tool_input carried this key.

    tool_input unreadable (not a mapping) -> also True: not readable does not mean synchronous,
    and the sanctioned path (pass false explicitly) costs nothing.
    """
    if not isinstance(tool_input, Mapping):
        return True
    return tool_input.get(SYNC_KEY) is not False


#: In JSON `run_in_background` should be a boolean; but **do not accept only booleans** —— payloads written as `"true"` / `1`
#: intend the same as `True`, and accepting only booleans would let them **slip silently** under this leg
#: (dev-review #17). ⛔ Only the **default** cell goes the opposite way from `dispatch_is_background`.
_TRUTHY = frozenset({"true", "1", "yes", "on"})


def bash_is_background(tool_input: Any) -> bool:
    """Will this Bash call run in the background.

    ⛔ **Opposite default to `dispatch_is_background`, do not copy it**: Bash's `run_in_background` defaults to
       **foreground** (it is `Agent` that defaults to background, see version stats in header note (2)); treating default as background would block
       every ordinary command in headless —— that is not tightening, that turns the gate into a noise source.
    Arguments unreadable -> False (cannot prove background, stay silent; same direction as "unrecognized entrypoint allows").
    ⚠ This leg judging "false" **does not mean** the command really runs in the foreground: the harness silently moves a foreground command that exceeds its timeout
      to the background, and that promotion leaves no trace in `tool_input` (see last item of header note "limits of reach").
    """
    if not isinstance(tool_input, Mapping):
        return False
    v = tool_input.get(BASH_BG_KEY)
    if v is True:
        return True
    if isinstance(v, str):
        return v.strip().lower() in _TRUTHY
    if isinstance(v, int) and not isinstance(v, bool):
        return v != 0
    return False


def _what(tool_input: Any) -> str:
    ti = tool_input if isinstance(tool_input, Mapping) else {}
    return str(ti.get("description") or ti.get("subagent_type")
               or ti.get("command") or "this dispatch").strip().replace("\n", " ")[:80]


_WHY_NOT_HEADLESS = ("Why: a headless session (`claude -p`) **exits as soon as the turn ends**, "
                     "and nothing and nobody will wake you again for \"background done\" or \"timer due\" —— "
                     "no one receives the notice and half-done work stays unwatched in the worktree.\n")

_WAIVER_LINE = ("Really need background -> the **launcher** sets env %s=1 (an export inside the session does not affect this gate).\n"
                % WAIVER_ENV)

#: Why these two tiers only speak and do not block —— **tell the agent in full**, or it will just see this stderr as noise.
#: Head of the "how to wait after starting something in the background" part of the speaking legs (shared by both modes). `_wait_advice` appends the wait command / stop way by mode.
_NO_SANCTIONED_PATH = (
    "⚠ This gate currently **does not block** this tier —— owner ruling: \"%s\"\n"
    "  · Starting background work is **allowed**; but if it is still running when the turn ends, the twin gate at Stop time, `require-foreground-wait`, will not let you stop, "
    "and names the task id + the `bg-wait <task id>` command to wait in the foreground;\n"
    "  · Do not count on \"make it foreground + raise the timeout\": this harness **silently moves** a **foreground** command that exceeds its timeout **to the background** "
    "(happens at the default 120s), and that one is named at Stop time too.\n"
    "**What you can do**: after starting it, wait in the foreground until done in the **same turn** (command below), then finish with the result; "
    "if you truly cannot, say \"this step is not done\" in your delivery, ⛔ do not end_turn expecting someone to wake you.\n"
    % _OWNER_RULING)


def _wait_advice(mode: str) -> str:
    """The "how to wait after starting background work" part of the speaking legs: always wait with `bg-wait` (bk-xxxxxxxx: the current CLI has no `TaskOutput`);
    the way to stop is given by what this session can actually call (`waitpath.MODE_*`: `MODE_BGWAIT` gets killtree only, others also `TaskStop`).
    Only source of the command shape: `stopjudge.wait_steps` → `bgwait.command_for` (deferred import: stopjudge imports this module in turn)."""
    from . import stopjudge
    restricted = stopjudge.bg_only(mode)
    stop = ("  Should not wait longer → stop it with the `killtree <pid>` that bg-wait prints, and state in your delivery that it did not finish.\n" if restricted else
            "  Should not wait longer → first %s, then %s (or the `killtree <pid>` that bg-wait prints), and state in your delivery that it did not finish.\n"
            % (stopjudge.load_command(), stopjudge.stop_command("<task id>")))
    return _NO_SANCTIONED_PATH + stopjudge.wait_steps(["<task id>"], restricted=restricted) + stop


def _advice(why: str, tool_input: Any = None, wait_mode: str = "") -> str:
    """What is said to the agent. **Every sanctioned path named must really work** ——
    the `Agent` one was measured waiting synchronously for 35 min 31 s and returning normally (a regression lock feeds each back into `decide` to verify it is allowed);
    the `Monitor` / background `Bash` tiers have **no** path to name, so they only speak and do not block (see header note).

    ⛔ Do not put a `% X` after this docstring to interpolate —— syntactically that is an **expression**, not a docstring,
       `__doc__` becomes `None`, and "the criteria description vanished" is silent (dev-review #18/#32).
       To interpolate, write the number into the sentence in the body (as the paragraphs below do).
    """
    what = _what(tool_input)

    if why == WHY_HEADLESS_MONITOR:
        return (
            "[headless-agent-gate] ⚠ `Monitor` used in a headless session: %s\n" % what
            + _WHY_NOT_HEADLESS
            + "  Measured: full test run in the background via `Monitor`, then yield waiting for the notice -> never received -> the whole round hung.\n"
            + _wait_advice(wait_mode)
            + _WAIVER_LINE)

    if why == WHY_HEADLESS_BACKGROUND_BASH:
        return (
            "[headless-agent-gate] ⚠ `%s: true` in a headless session: %s\n" % (BASH_BG_KEY, what)
            + _WHY_NOT_HEADLESS
            + _wait_advice(wait_mode)
            + _WAIVER_LINE)

    if why == WHY_WAIVED:
        return ("[headless-agent-gate] Allowed: headless background action, %s=1 is set —— "
                "allowed is not safe: the process exits when the turn ends and background work is killed with it.\n" % WAIVER_ENV)

    if why == WHY_INPUT_UNREADABLE:
        head = ("[headless-agent-gate] Blocked: dispatching an Agent in a headless session, but cannot read %s —— "
                "and it defaults to background (%s)\n" % (SYNC_KEY, what))
    else:
        head = ("[headless-agent-gate] Blocked: in a headless session (claude -p, nobody is waiting for it) "
                "work may not be handed to a background Agent: %s\n" % what)
    return (
        head
        + "Why: once the main session ends its turn, a background agent has only about %ds of grace before it is killed along with the process "
          "(measured 588/596/596/599/602s); no one receives the notice and half-done work stays unwatched in the worktree.\n" % GRACE_SECONDS
        + "Sanctioned path (just do it; measured on the same case, waiting synchronously for 35 minutes returned normally):\n"
          "  Add \"%s\": %s explicitly to the Agent arguments, wait for it synchronously, continue once you have the result "
          "(for parallel work, go one at a time).\n" % (SYNC_KEY, SYNC_VALUE)
        + "Do not change it to \"send it off and wrap up yourself\" —— that is exactly what this gate blocks.\n"
        + "Really need background (read-only research taking < %ds in total) -> the launcher sets env %s=1; "
          "an export inside the session does not affect this gate.\n" % (GRACE_SECONDS, WAIVER_ENV)
    )


#: Compatibility with the old name (only for the `Agent` tier is it still fairly a "deny"). ⛔ New code uses `_advice`.
deny_message = _advice


def decide(*, tool_name: Any, tool_input: Any, entrypoint: Any, waived: bool = False,
           wait_mode: str = "") -> Decision:
    """Single entry: tool out of reach / not headless / not background → allow silently; escape hatch → allow and record;
    `Monitor` / background `Bash` → allow but speak (no path to offer); background `Agent` → block."""
    name = str(tool_name or "")
    if name not in WATCHED_TOOLS:
        return Decision(ALLOW, WHY_NOT_WATCHED_TOOL, "")

    if not is_headless(entrypoint):
        return Decision(ALLOW, WHY_INTERACTIVE, "")

    if name == BASH_TOOL:
        if not bash_is_background(tool_input):
            return Decision(ALLOW, WHY_FOREGROUND, "")
        why = WHY_HEADLESS_BACKGROUND_BASH
    elif name == MONITOR_TOOL:
        why = WHY_HEADLESS_MONITOR
    else:
        if not dispatch_is_background(tool_input):
            return Decision(ALLOW, WHY_SYNCHRONOUS, "")
        why = WHY_INPUT_UNREADABLE if not isinstance(tool_input, Mapping) else WHY_HEADLESS_BACKGROUND

    if waived:
        return Decision(ALLOW, WHY_WAIVED, _advice(WHY_WAIVED, tool_input))
    # ★ Block or not is judged **from `SANCTIONED_PATH` only** (tiers without a registered path —— including new ones someone forgets to register ——
    #   all speak and allow; failure direction = "one block less but recorded", never deny without a path).
    if SANCTIONED_PATH.get(why) is None:
        return Decision(ALLOW, why, _advice(why, tool_input, wait_mode))
    return Decision(DENY, why, _advice(why, tool_input))
