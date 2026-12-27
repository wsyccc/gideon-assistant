# -*- coding: utf-8 -*-
"""Registry of the global Claude checks: which there are, their event / matcher, what the command in settings.json looks like, violating samples.

Runs on the target machines' own /usr/bin/python3 (friday / rusty / server / mac), stdlib only; the controller and tests read the same copy.
⛔ Samples are only fed to the check scripts to judge, never executed. Doc: docs/design/claude-checks.md.
"""
from __future__ import annotations

import json

#: Relative to the home directory: `releases/<version>/` + `current` symlink.
ROOT_REL = ".local/share/gideon/claude-checks"
STATE_REL = ".local/state/gideon/claude-checks"
#: How "this entry is ours" is recognised in settings.json.
MARK = "gideon/claude-checks/current/run.py"
PYTHON = "/usr/bin/python3"
CONFIG_DIRS = (".claude", ".claude_all")

PRE = "PreToolUse"
_HEADLESS = {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli", "ALLOW_BACKGROUND_AGENT": ""}
_TASK = [{"id": "gdcheck01", "type": "shell", "status": "running", "command": "sleep 600"}]


def _bash(command, **extra):
    return dict({"hook_event_name": PRE, "tool_name": "Bash", "tool_input": {"command": command}, "cwd": "/tmp"}, **extra)


#: name / legacy (bare command name of dev-harness) / slots ((event, matcher)…) / timeout / hosts (empty = all)
#: bad = samples that must be blocked [(payload, env)]; ok = samples that must pass.
#: "@TRANSCRIPT" / "@EMPTY" in a payload are replaced with temp files by the self-test (sub-agent transcript / empty transcript).
CHECKS = (
    {"name": "sync-agent-dispatch", "legacy": "require-sync-agent-dispatch", "timeout": 10,
     "slots": ((PRE, "Agent"), (PRE, "Bash"), (PRE, "Monitor")),
     "bad": [({"hook_event_name": PRE, "tool_name": "Agent",
               "tool_input": {"prompt": "implement it", "run_in_background": True}}, _HEADLESS)],
     "ok": [({"hook_event_name": PRE, "tool_name": "Agent",
              "tool_input": {"prompt": "implement it", "run_in_background": False}}, _HEADLESS)]},
    {"name": "orphan-background-job", "legacy": "block-orphan-background-job", "timeout": None,
     "slots": ((PRE, "Bash"),),
     "bad": [(_bash("sleep 600 & P=$(jobs -p); kill $P"), {})],
     "ok": [(_bash("sleep 600 & P=$!; kill $P"), {})]},
    {"name": "safe-prose-quoting", "legacy": "require-safe-prose-quoting", "timeout": 10,
     "slots": ((PRE, "Bash"),),
     "bad": [(_bash('git commit -m "fix `zz_not_a_command` handling"'), {})],
     "ok": [(_bash("git commit -m 'fix `zz_not_a_command` handling'"), {})]},
    {"name": "no-gate-bypass", "legacy": "require-no-gate-bypass", "timeout": 10,
     "slots": ((PRE, "Bash"),),
     "bad": [(_bash("git commit --no-verify -m x"), {}), (_bash("HUSKY=0 git push origin main"), {})],
     "ok": [(_bash("git push -n origin main"), {})]},
    {"name": "process-identity", "legacy": "require-process-identity", "timeout": 10,
     "slots": ((PRE, "Bash"),),
     "bad": [(_bash("pkill -f pytest"), {}), (_bash("killall node"), {})],
     "ok": [(_bash("pgrep -fl pytest"), {})]},
    {"name": "pipe-verdict", "legacy": "require-pipe-verdict", "timeout": 10,
     "slots": ((PRE, "Bash"),),
     "bad": [(_bash("git push origin main 2>&1 | tail -40"), {})],
     "ok": [(_bash("set -o pipefail; git push origin main 2>&1 | tail -40"), {})]},
    {"name": "foreground-wait", "legacy": "require-foreground-wait", "timeout": 10,
     "slots": (("Stop", "*"),),
     "bad": [({"hook_event_name": "Stop", "background_tasks": _TASK}, _HEADLESS)],
     "ok": [({"hook_event_name": "Stop", "background_tasks": []}, _HEADLESS)]},
    {"name": "subagent-bg-settled", "legacy": "require-subagent-bg-settled", "timeout": 10,
     "slots": (("SubagentStop", "*"),),
     "bad": [({"hook_event_name": "SubagentStop", "background_tasks": _TASK, "agent_id": "a1",
               "agent_transcript_path": "@TRANSCRIPT"}, _HEADLESS)],
     "ok": [({"hook_event_name": "SubagentStop", "background_tasks": [], "agent_id": "a1",
              "agent_transcript_path": "@TRANSCRIPT"}, _HEADLESS)]},
    {"name": "ha-notes-read", "legacy": "require-ha-notes-read", "timeout": 10, "hosts": ("rusty",),
     "slots": ((PRE, "Bash"),),
     "bad": [(_bash("ssh hassio@10.0.1.252 'sudo ha core restart'", transcript_path="@EMPTY"), {})],
     "ok": [(_bash("ssh hassio@10.0.1.252 'cat /homeassistant/configuration.yaml'", transcript_path="@EMPTY"), {})]},
)


def check(name):
    return next(c for c in CHECKS if c["name"] == name)


def checks_for(host):
    return tuple(c for c in CHECKS if not c.get("hosts") or host in c["hosts"])


def alarm_json(name, event):
    """Notice to the session when a check did not run (stdout JSON; no block, but ⛔ never silent)."""
    text = ("⚠ Gideon global check %s is missing or broken; this action **did not go through it**. Tell Alex; fix: in the Gideon repo run "
            "bin/gideon-python services/claude_checks/run.py apply" % name)
    out = {"systemMessage": text}
    if event == PRE:
        out["hookSpecificOutput"] = {"hookEventName": PRE, "additionalContext": text}
    return json.dumps(out, ensure_ascii=False)


def command_for(item):
    """The entry in settings.json. Script missing / interpreter fails / crash (rc not 0 or 2) → log to broken.log + notice, ⛔ never pass silently."""
    name = item["name"]
    notice = alarm_json(name, item["slots"][0][0]).replace("'", "")
    return ('r="$HOME/%(root)s/current/run.py"; c=missing; if [ -f "$r" ]; then %(py)s "$r" %(name)s; c=$?; '
            'case $c in 0|2) exit $c;; esac; fi; d="$HOME/%(state)s"; mkdir -p "$d"; '
            'echo "$(date +%%s) %(name)s rc=$c" >> "$d/broken.log"; printf \'%%s\\n\' \'%(notice)s\'; exit 0'
            % {"root": ROOT_REL, "py": PYTHON, "name": name, "state": STATE_REL, "notice": notice})
