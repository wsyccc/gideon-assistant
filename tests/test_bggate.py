# -*- coding: utf-8 -*-
"""Background-work gate: in headless mode a background Agent is blocked, Monitor / background Bash pass with a note,
and Stop blocks while background work is unfinished.

Feeds real-shaped hook input via `hooks._main` (Claude Code 2.1.302: PreToolUse tool_name/tool_input; Stop background_tasks).
"""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from gideon.dev import bggate as BG
from gideon.dev import hooks

ROOT = Path(__file__).resolve().parents[1]
HEADLESS, TUI = "sdk-cli", "cli"


def _feed(monkeypatch, capsys, event, payload, entrypoint=HEADLESS, waiver=None):
    if entrypoint is None:
        monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
    else:
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", entrypoint)
    if waiver is None:
        monkeypatch.delenv(BG.WAIVER_ENV, raising=False)
    else:
        monkeypatch.setenv(BG.WAIVER_ENV, waiver)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    rc = hooks._main(event)
    out = capsys.readouterr()
    return rc, out.out, out.err


def _agent(**ti):
    return {"session_id": "s1", "hook_event_name": "PreToolUse", "tool_name": "Agent",
            "tool_input": {"description": "check HA", "prompt": "x", "subagent_type": "gideon-ha", **ti}}


def _stop(tasks, active=False):
    return {"session_id": "s1", "hook_event_name": "Stop", "stop_hook_active": active,
            "last_assistant_message": "done", "background_tasks": tasks, "session_crons": []}


SHELL_RUNNING = {"id": "bquv5feyc", "type": "shell", "status": "running", "description": "full test suite",
                 "command": "bin/gideon-python -m pytest -q"}


@pytest.mark.parametrize("ti", [{}, {"run_in_background": True}, {"run_in_background": None}])
def test_headless_background_agent_denied(monkeypatch, capsys, ti):
    # Red when: a default (key missing = background since 2.1.195) or explicit-true Agent is not blocked in headless mode
    rc, _, err = _feed(monkeypatch, capsys, "pre-agent", _agent(**ti))
    assert rc == 2
    assert '"run_in_background": false' in err and "headless" in err


def test_sanctioned_path_really_passes(monkeypatch, capsys):
    # Red when: feeding back the right path from the block message (explicit false) is still blocked or noisy — the gate offered an impassable path
    rc, out, err = _feed(monkeypatch, capsys, "pre-agent", _agent(run_in_background=False))
    assert (rc, out, err) == (0, "", "")


def test_unreadable_agent_input_counts_as_background():
    # Red when: unreadable input is treated as synchronous and allowed (unreadable is not synchronous)
    d = BG.decide_pre(tool_name="Agent", tool_input="garbage", entrypoint=HEADLESS)
    assert d.action == BG.DENY


@pytest.mark.parametrize("ep", [TUI, None, ""])
def test_interactive_sessions_untouched(monkeypatch, capsys, ep):
    # Red when: in an interactive session (or unknown entrypoint) a background Agent / Monitor / background Bash / Stop is blocked or noisy
    assert _feed(monkeypatch, capsys, "pre-agent", _agent(), entrypoint=ep) == (0, "", "")
    mon = {"tool_name": "Monitor", "tool_input": {"command": "until x; do sleep 2; done"}}
    assert _feed(monkeypatch, capsys, "pre-agent", mon, entrypoint=ep) == (0, "", "")
    assert _feed(monkeypatch, capsys, "stop", _stop([SHELL_RUNNING]), entrypoint=ep) == (0, "", "")
    d = BG.decide_pre(tool_name="Bash", tool_input={"command": "x", "run_in_background": True}, entrypoint=ep)
    assert d.action == BG.ALLOW and d.message == ""


def test_headless_monitor_noted_not_denied(monkeypatch, capsys):
    # Red when: Monitor is blocked (the only legitimate way to wait on a condition in headless mode) or allowed silently (the agent never sees the reminder)
    mon = {"tool_name": "Monitor", "tool_input": {"description": "wait for relay", "command": "until x; do sleep 2; done"}}
    rc, out, _ = _feed(monkeypatch, capsys, "pre-agent", mon)
    assert rc == 0
    ctx = json.loads(out)["hookSpecificOutput"]
    assert ctx["hookEventName"] == "PreToolUse" and "Stop gate" in ctx["additionalContext"]


@pytest.mark.parametrize("v,bg", [(True, True), ("true", True), (1, True), (False, False), (None, False), ("0", False)])
def test_bash_background_detection(v, bg):
    # Red when: Bash is treated as background by default (every command gets noisy) or "true" / 1 slip through
    assert BG.bash_is_background({"command": "x", "run_in_background": v}) is bg


def test_pre_bash_notes_background_bash_but_keeps_rc(monkeypatch, capsys):
    # Red when: background Bash is blocked in headless mode (owner allows it) / silent; foreground Bash gets an extra note; the write gate's rc is swallowed
    monkeypatch.setattr(hooks, "bash_pre_write", lambda *a, **k: (0, ""))
    bg = {"session_id": "s1", "tool_name": "Bash", "tool_input": {"command": "sleep 1; echo", "run_in_background": True}}
    rc, out, _ = _feed(monkeypatch, capsys, "pre-bash", bg)
    assert rc == 0 and "additionalContext" in out
    fg = {**bg, "tool_input": {"command": "ls"}}
    assert _feed(monkeypatch, capsys, "pre-bash", fg) == (0, "", "")
    monkeypatch.setattr(hooks, "bash_pre_write", lambda *a, **k: (2, "write gate blocked"))
    rc, out, err = _feed(monkeypatch, capsys, "pre-bash", bg)
    assert rc == 2 and "write gate blocked" in err


def test_waiver_from_launcher_env(monkeypatch, capsys):
    # Red when: the launcher set the escape hatch and it still blocks, or passes without a trace; 0 is treated as on
    rc, out, _ = _feed(monkeypatch, capsys, "pre-agent", _agent(), waiver="1")
    assert rc == 0 and BG.WAIVER_ENV in out
    assert _feed(monkeypatch, capsys, "pre-agent", _agent(), waiver="0")[0] == 2


@pytest.mark.parametrize("active", [False, True])
def test_stop_blocks_when_background_in_flight(monkeypatch, capsys, active):
    # Red when: background tasks are still running at headless turn end and it passes (tasks get killed when the process exits); stop_hook_active treated as exemption
    agent = {"id": "a7", "type": "subagent", "status": "pending", "description": "check", "agent_type": "gideon-ha"}
    rc, out, _ = _feed(monkeypatch, capsys, "stop", _stop([SHELL_RUNNING, agent], active=active))
    assert rc == 0
    d = json.loads(out)
    assert d["decision"] == "block"
    assert "bquv5feyc" in d["reason"] and "a7" in d["reason"] and 'TaskStop(task_id="bquv5feyc")' in d["reason"]


def test_stop_ignores_terminal_and_counts_unknown_status():
    # Red when: finished tasks still block (can never stop), or unknown statuses count as finished (fail-closed)
    done = [{**SHELL_RUNNING, "status": s} for s in ("completed", "failed", "killed", "stopped")]
    assert BG.decide_stop(entrypoint=HEADLESS, payload=_stop(done)).action == BG.ALLOW
    assert BG.decide_stop(entrypoint=HEADLESS, payload=_stop([])).action == BG.ALLOW
    weird = [{**SHELL_RUNNING, "status": "backgrounded"}, "not-a-dict"]
    d = BG.decide_stop(entrypoint=HEADLESS, payload=_stop(weird))
    assert d.action == BG.DENY and len(BG.in_flight(weird)) == 2


def test_stop_without_task_list_is_noted_not_blocked(monkeypatch, capsys):
    # Red when: an old version without the background_tasks field blocks hard, or stays silent (undecidable != none)
    rc, out, err = _feed(monkeypatch, capsys, "stop", {"hook_event_name": "Stop", "stop_hook_active": False})
    assert rc == 0 and out == "" and "background_tasks" in err


def test_messages_do_not_point_at_removed_taskoutput():
    # Red when: copying the sibling harness's message tells the agent to call TaskOutput (removed in 2.1.302, impassable)
    msgs = [BG.stop_message(BG.in_flight([SHELL_RUNNING])), BG.note_message("Monitor", {}),
            BG.note_message("Bash", {}), BG.agent_deny_message({})]
    assert not any("TaskOutput(" in m for m in msgs)
    assert all("for i in" in m for m in msgs[:3])        # foreground polling path (does not start with sleep)


def test_settings_wire_pre_agent_and_stop():
    # Red when: settings.json does not wire pre-agent for Agent/Monitor or the Stop hook — the gate would be dead
    cfg = json.loads((ROOT / ".claude/settings.json").read_text())["hooks"]
    pre = {g.get("matcher", ""): [h["command"] for h in g["hooks"]] for g in cfg["PreToolUse"]}
    agent_m = [m for m, cmds in pre.items() if any(c.endswith(" hook pre-agent") for c in cmds)]
    assert agent_m and {"Agent", "Monitor"} <= set(agent_m[0].split("|"))
    assert any(h["command"].endswith(" hook stop") for g in cfg["Stop"] for h in g["hooks"])


def test_dispatch_prompt_tells_sync_agent():
    # Red when: the dispatch prompt tells sessions to "consult a subagent" without saying synchronous — dispatched sessions hit the gate immediately
    from gideon.dev import dispatch as D
    assert '"run_in_background": false' in D.PROMPT


def test_every_wired_hook_event_is_accepted_by_cli():
    # Red when: an event wired in config is not in the cli choices -> argparse rc 2 = every call is "blocked" (interactive too);
    #           this was caught for real when pre-agent / stop were added without updating the cli allow-list
    import re
    import subprocess
    events = set()
    for cfg in (".claude/settings.json", ".codex/hooks.json", ".qwen/settings.json"):
        f = ROOT / cfg
        if f.exists():
            events |= set(re.findall(r"gideon-dev hook ([a-z-]+)", f.read_text()))
    assert {"pre-agent", "stop"} <= events and events <= set(hooks.EVENTS)
    for ev in ("pre-agent", "stop"):
        r = subprocess.run([str(ROOT / "bin/gideon-dev"), "hook", ev], input="{}", capture_output=True, text=True,
                           env={**__import__("os").environ, "CLAUDE_CODE_ENTRYPOINT": "cli"}, timeout=60)
        assert r.returncode == 0, r.stderr
