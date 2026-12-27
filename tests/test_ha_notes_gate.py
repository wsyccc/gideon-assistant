# -*- coding: utf-8 -*-
"""rusty's ha-notes-read: before changing the machines of the home Home Assistant, the session must have read AGENT_NOTES.md.

Each case runs the command from settings.json, feeds a PreToolUse payload and looks at the real exit code. Fake home dir + fake transcript;
⛔ samples are only fed to the check script, never executed. Manual: docs/design/claude-checks-ha.md.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from gideon.node import claude_checks_install as N

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src/gideon/node/claude_checks"
REG = N.load_registry(str(SRC))
NAME = "ha-notes-read"
DENY_TEXT = "the session must read the ops overview /homeassistant/AGENT_NOTES.md"
READ_CMD = "ssh hassio@10.0.1.252 'cat /homeassistant/AGENT_NOTES.md'"


def install(home: Path) -> None:
    root = home / REG.ROOT_REL
    release = root / "releases" / "t"
    shutil.copytree(SRC, release, ignore=shutil.ignore_patterns("__pycache__"))
    (root / "current").symlink_to(release)


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    h.mkdir()
    install(h)
    return h


def use(name: str, **inp) -> dict:
    return {"type": "tool_use", "name": name, "input": inp}


def write_transcript(tmp_path: Path, *blocks: dict) -> str:
    p = tmp_path / "t.jsonl"
    rows = [{"message": {"content": [b]}} for b in (use("Bash", command="ls"), *blocks)]
    p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return str(p)


@pytest.fixture
def unread(tmp_path):
    """A transcript that exists but never read the notes (a missing one takes the let-through leg and can't test blocking)."""
    return write_transcript(tmp_path)


def run(home: Path, command, transcript="", *, tool="Bash", raw=None):
    payload = raw if raw is not None else json.dumps(
        {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {"command": command},
         "transcript_path": transcript}, ensure_ascii=False)
    return subprocess.run(["/bin/sh", "-c", REG.command_for(REG.check(NAME))], input=payload.encode("utf-8"),
                          capture_output=True, timeout=30, env={"HOME": str(home), "PATH": os.environ["PATH"]})


def assert_blocked(r):
    assert r.returncode == 2 and DENY_TEXT in r.stderr.decode(), (r.returncode, r.stdout, r.stderr)


def assert_allowed(home, r):
    """Let through and the check really ran (not via the "missing / broken" leg)."""
    assert r.returncode == 0 and not r.stdout and not (home / REG.STATE_REL / "broken.log").exists(), (
        r.returncode, r.stdout, r.stderr)


# Red: drop any one signal / verb class and that cell is let through.
@pytest.mark.parametrize("command", [
    # the three machines' IPs
    "ssh root@10.0.1.252 'mkdir /tmp/y'",
    "ssh root@10.0.1.253 virsh shutdown haos",
    "ssh root@10.0.1.4 'docker exec npm nginx -s reload'",
    "curl -X POST http://10.0.1.252:8123/api/services/light/turn_on",
    # spellings without an IP
    "ssh hassio@ha.local 'sudo reboot'",
    "sudo mkdir /homeassistant/www",
    "ssh npm 'sed -i s/a/b/ /data/nginx_proxy/1.conf'",
    "curl -H \"Authorization: Bearer $SUPERVISOR_TOKEN\" http://supervisor/core/api/services/script/reload",
    # the root path /config inside the HA container
    "cp a.yaml /config/packages/a.yaml",
    "echo x > /config/automations.yaml",
    "echo x | tee /config/automations.yaml",
    "rsync a /tmp && mv /tmp/a \"/config/a\"",
])
def test_ha_mutation_without_notes_is_blocked(home, unread, command):
    assert_blocked(run(home, command, unread))


# Red: drop the "modifying" condition and read commands are blocked.
@pytest.mark.parametrize("command", [
    "ssh hassio@10.0.1.252 'cat /config/configuration.yaml'",
    "ssh root@10.0.1.253 virsh list --all",
    "curl -s http://10.0.1.252:8123/api/states",
    "ping -c 1 10.0.1.4",
])
def test_reads_pass(home, unread, command):
    assert_allowed(home, run(home, command, unread))


# Red: `/config` falls back to bare substring / IP to substring match (false blocks seen for real).
@pytest.mark.parametrize("command", [
    "mkdir -p src/features/x/config && cp /tmp/x.ts src/features/x/config/chains.ts",
    "mv /Users/rusty/Work/repo/config/a.ts /Users/rusty/Work/repo/config/b.ts",
    "rm -f ./config/old.json",
    "sed -i '' 's/a/b/' packages/web/config/vite.ts",
    "ssh root@10.0.1.40 'rm -rf /tmp/x'",
    "ssh root@10.0.1.45 'mkdir /tmp/y'",
    "ssh root@10.10.0.1.4 'mkdir /tmp/y'",
])
def test_lookalikes_are_not_home_assistant(home, unread, command):
    assert_allowed(home, run(home, command, unread))


# Red: drop "let through if the command references the notes" and the notes can't be read or edited.
@pytest.mark.parametrize("command", [
    READ_CMD,
    "ssh hassio@10.0.1.252 'sudo tee -a /homeassistant/AGENT_NOTES.md' < /tmp/add.md",
])
def test_commands_on_the_notes_pass(home, unread, command):
    assert_allowed(home, run(home, command, unread))


# Red: one of the Bash / Read ways of reading not recognized.
@pytest.mark.parametrize("block", [
    use("Bash", command=READ_CMD),
    use("Read", file_path="/tmp/AGENT_NOTES.md"),
], ids=["bash", "read"])
def test_after_reading_the_notes_it_passes(home, tmp_path, block):
    assert_allowed(home, run(home, "cp a.yaml /config/packages/a.yaml", write_transcript(tmp_path, block)))


# Red: "already read" degrades to a substring search of the transcript: block text / a mention / another tool carrying the name counts as read.
@pytest.mark.parametrize("block", [
    {"type": "text", "text": "I should read AGENT_NOTES.md first"},
    {"type": "tool_result", "content": DENY_TEXT},
    use("Grep", pattern="AGENT_NOTES.md"),
    use("Bash", command="ls", description="see whether AGENT_NOTES.md exists"),
], ids=["text", "deny-echo", "other-tool", "description"])
def test_mentioning_the_notes_is_not_reading_them(home, tmp_path, block):
    assert_blocked(run(home, "cp a.yaml /config/packages/a.yaml", write_transcript(tmp_path, block)))


# Red: blocks instead on non-Bash / unreadable payload / no transcript.
def test_nothing_to_judge_passes(home, unread, tmp_path):
    change = "cp a.yaml /config/packages/a.yaml"
    for r in (run(home, change, unread, tool="Write"), run(home, "", raw="not json"),
              run(home, "", raw="[1]"), run(home, change), run(home, change, str(tmp_path / "gone.jsonl"))):
        assert_allowed(home, r)


# Red: the check itself erroring blocks everything (even the commands that fix it), or lets through silently.
def test_its_own_failure_passes_but_is_reported(home, tmp_path):
    bad = write_transcript(tmp_path, {"type": "tool_use", "name": "Bash", "input": "AGENT_NOTES.md"})
    r = run(home, "cp a.yaml /config/packages/a.yaml", bad)
    assert r.returncode == 0 and "not go through it" in json.loads(r.stdout)["systemMessage"], (r.stdout, r.stderr)
    assert NAME in (home / REG.STATE_REL / "broken.log").read_text()


# Red: hooked on another machine, or not hooked on rusty.
def test_hooked_on_rusty_only():
    assert [h for h in ("friday", "rusty", "server", "mac")
            if NAME in {c["name"] for c in REG.checks_for(h)}] == ["rusty"]
    assert REG.check(NAME)["slots"] == (("PreToolUse", "Bash"),)
