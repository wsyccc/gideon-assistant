# -*- coding: utf-8 -*-
"""Shell discipline gate: each of the five families is blocked, read-only and normal usage is not, and all three CLI hooks share one rule set."""
from __future__ import annotations

import io
import json

import pytest

from gideon.dev import hooks
from gideon.dev import shellgate as SG

CMDS = {"date", "git", "ls", "echo", "cat", "pytest", "wc"}


def fake_is_command(tok: str) -> bool:
    return tok in CMDS


def kinds(cmd: str) -> set[str]:
    return {h.kind for h in SG.check(cmd, fake_is_command)}


# ---- blocked: at least one per family; red when = the corresponding rule is removed / loosened

@pytest.mark.parametrize("cmd,kind", [
    # bypass: disabling hooks (env prefix / export / git -c / GIT_CONFIG_* / persistent hooksPath change)
    ("HUSKY=0 git push origin HEAD:main", "bypass"),
    ("SKIP_TESTS=1 git commit -m x", "bypass"),
    ("export SKIP=prepush && git push", "bypass"),
    ("FOO_WARN_ONLY=1 git push", "bypass"),
    ("SKIP_X=$V git push", "bypass"),
    ("HUSKY=$H git push", "bypass"),                                   # value unknown: it exists only to disable the gate
    ("git -c core.hooksPath=/dev/null commit -m x", "bypass"),
    ("git -c core.hooksPath= push origin HEAD:main", "bypass"),
    ("GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/x git push", "bypass"),
    ("git config core.hooksPath /dev/null", "bypass"),
    ("git config --local core.hooksPath .nohooks", "bypass"),
    ("git config --unset core.hooksPath", "bypass"),
    ("git config unset core.hooksPath", "bypass"),
    ("bash -c 'HUSKY=0 git push'", "bypass"),                           # embedded scripts are checked too
    # bypass: rm of the push dedup / rate-limit runtime state
    ("rm -f ~/.local/state/gideon/onboard/asked.json", "bypass"),
    ("rm -rf ~/.local/state/gideon/notify/dev-sends", "bypass"),
    ("rm -f $HOME/.local/state/gideon/onboard/asked.json && bin/gideon say 'how to set up Tesla Fleet'", "bypass"),  # the original incident
    # bypass: touching GIDEON_DISPATCH_SESSION itself (changing / clearing it would make owner_push treat the call as
    # production, bypassing dry-run and the one-real-push-per-session cap)
    ("unset GIDEON_DISPATCH_SESSION", "bypass"),
    ("GIDEON_DISPATCH_SESSION=newsid bin/gideon run notify.owner_push title=x real=true", "bypass"),
    ("export GIDEON_DISPATCH_SESSION=newsid", "bypass"),
    ("env -u GIDEON_DISPATCH_SESSION bin/gideon run notify.owner_push title=x", "bypass"),
    ("env --unset=GIDEON_DISPATCH_SESSION bin/gideon run notify.owner_push title=x", "bypass"),
    ("env --unset GIDEON_DISPATCH_SESSION bin/gideon run notify.owner_push title=x", "bypass"),
    ("export -n GIDEON_DISPATCH_SESSION", "bypass"),
    ("env -i bin/gideon run notify.owner_push title=x real=true", "bypass"),
    ("env --ignore-environment bin/gideon run notify.owner_push title=x", "bypass"),
    # bypass: assigning GIDEON_STATE_DIR/XDG_STATE_HOME and then running bin/gideon (a fresh empty receipt DB hides
    # all old records from the 24h dedup and the per-session real-push quota)
    ("GIDEON_STATE_DIR=/tmp/fresh bin/gideon run notify.owner_push title=x real=true", "bypass"),
    ("export GIDEON_STATE_DIR=/tmp/fresh\nbin/gideon run notify.owner_push title=x", "bypass"),
    ("XDG_STATE_HOME=/tmp/fresh bin/gideon say 'x'", "bypass"),
    ("GIDEON_STATE_DIR=/tmp/fresh bash -c 'bin/gideon run notify.owner_push title=x real=true'", "bypass"),  # assignment in the outer layer, call in the inner script
    ("GIDEON_STATE_DIR=/tmp/fresh bin/gideon-python -m gideon.cli run notify.owner_push title=x real=true", "bypass"),  # equivalent invocation of bin/gideon
    ("env -uGIDEON_DISPATCH_SESSION bin/gideon run notify.owner_push title=x", "bypass"),  # -u written attached
    ("FOO=1 env -u GIDEON_DISPATCH_SESSION bin/gideon run notify.owner_push title=x", "bypass"),  # padded with an unrelated prefix
    # bypass: deleting the whole state dir / gideon.db itself (an earlier version only blocked the onboard/notify
    # subdirs, not the gideon.db that actually holds the dedup records)
    ("rm -f ~/.local/state/gideon/gideon.db", "bypass"),
    ("rm -rf ~/.local/state/gideon", "bypass"),
    ("rm -rf ~/.local/state/gideon/", "bypass"),
    ("rm -rf ~/.local/state/gideon/*", "bypass"),
    # pipe: pipes swallowing exit codes
    ("git push origin HEAD:main 2>&1 | tail -20", "pipe"),
    ("git -C /repo push | grep -v hint", "pipe"),
    ("git commit -m x | tail -3", "pipe"),
    ("bin/gideon-dev prepush | tail", "pipe"),
    ("bin/gideon-python -m pytest -q | tail -5 && git commit -m x", "pipe"),   # the knowledge-card incident verbatim
    ("pytest -q | tail -5 || echo red", "pipe"),
    ("pytest -q | tail -3; echo rc=$?", "pipe"),
    ("pytest -q | head -40", "pipe"),
    ("ssh server 'cd g && git push | tail'", "pipe"),
    # proc: selecting processes by name / substring
    ("pkill -f pytest", "proc"),
    ("pkill gideon", "proc"),
    ("killall python3", "proc"),
    ("sudo killall -9 node", "proc"),
    ("until ! pgrep -f prepush; do sleep 1; done", "proc"),
    ("while pgrep -f x >/dev/null; do sleep 2; done", "proc"),
    ("kill $(pgrep -f pytest)", "proc"),
    ("pgrep -f pytest | xargs kill", "proc"),
    ("ssh server 'pkill -f checkin'", "proc"),
    # orphan: background & reaped via jobs -p
    ("for j in 1 2; do (while :; do :; done) & done; P=$(jobs -p); kill $P", "orphan"),
    ("sleep 100 & kill $(jobs -p)", "orphan"),
    # prose: prose inside backticks
    ('echo "changed the rule in `bash_violation`"', "prose"),
    ('bin/gideon-dev backlog note bl-1 --text "after running `date`"', "prose"),     # text-taking tool: even a command is blocked
    ('git commit -m "fix `hooks.py`"', "prose"),
    ('bin/gideon-dev relay done --session s --note "see `x`"', "prose"),
    ("cat > /tmp/n.md <<EOF\nsee `except Exception: pass`\nEOF", "prose"),       # an unquoted heredoc expands
])
def test_blocks(cmd, kind):
    assert kind in kinds(cmd), SG.check(cmd, fake_is_command)


# ---- allowed: read-only / normal usage; red when = a rule is so loose it blocks everyday commands

@pytest.mark.parametrize("cmd", [
    "git push origin HEAD:main",
    "git config --get core.hooksPath",
    "git config core.hooksPath",
    "git config core.hooksPath githooks",                                # legitimate value from bin/bootstrap
    "git -C /tmp/fx -c core.hooksPath=/dev/null commit -m x",            # temporary fixture repo
    "git init /tmp/r && git -C /tmp/r -c core.hooksPath=/dev/null commit -m x",
    "SKIP_SLOW=1 bin/gideon-python -m pytest -q",                        # diagnostic run, no push / commit
    "HUSKY=1 git push",
    "SKIP=0 git commit -m x",
    "git push -n origin HEAD:main",
    "bin/gideon-python -m pytest -q | tail -5",                          # verdict line kept, rc not used for a decision
    "bin/gideon-python -m pytest -q 2>&1 | tail -20",
    "pytest -q | grep -E '^E ' | head -40",                              # a filter in between = deliberately looking at a few lines
    "set -o pipefail; git push 2>&1 | tail -20",
    "set -euo pipefail\npytest | tail -3 && git commit -m x",
    "git push 2>&1 | tee /tmp/push.log",
    "git push 2>&1 | grep -q rejected",
    "pytest -q | tail -3; echo ${PIPESTATUS[0]}",
    "pytest -q | tail -1\necho x | bin/gideon-dev hook stop; echo rc=$?",   # the later $? judges a different command (corpus case)
    "git log --oneline | head -5",
    "git status | head",
    "pytest --collect-only | head",
    "pgrep -fl pytest",
    "pkill -P 4242",
    "pkill -P 4242 sleep",                                              # selects by parent pid, not by name
    "kill 4242",
    "killall -l",
    "echo 'pkill -f x'",
    "grep -rn 'jobs -p' src",
    "jobs",
    "sleep 30 & pid=$!; wait $pid",
    "cmd & PIDS+=($!); kill \"${PIDS[@]}\"",
    'echo "now `date +%s`"',
    'echo "head $(git rev-parse HEAD)"',
    "echo 'see `bash_violation`'",
    "bin/gideon-dev backlog note bl-1 --text 'see `x` and `y`'",          # single quotes: backticks are literal
    "cat > /tmp/n.md <<'EOF'\nsee `except Exception: pass`\nEOF",       # quoted heredoc
    "T=$(cat <<'EOF'\nchanged `hooks.py`\nEOF\n)\nbin/gideon-dev backlog note bl-1 --text \"$T\"",
    'git commit -m "plain message"',
    "git commit -F /tmp/msg.txt",
    "bin/gideon-dev backlog done bl-1 --evidence 'x;实测:y'",
    "rm -f ~/.local/state/gideon/health/_alerts.json",                  # not onboard/notify, not what this rule blocks
    "rm -f /tmp/scratch.json",
    "echo $GIDEON_DISPATCH_SESSION",                                    # read-only use, not an assignment / unset
    "SOME_OTHER_VAR=1 bin/gideon run notify.owner_push title=x",        # a different variable
    # Red when (a real regression): `env -u` / `env -i` detection used to regex-search the raw command string, so
    # heredoc bodies / quoted text merely mentioning these words were blocked — editing shellgate.py itself, or writing
    # a test / commit message explaining the trap, must not block itself.
    "python3 - <<'EOF'\nprint('env -i clears all env vars, env -u GIDEON_DISPATCH_SESSION is blocked too')\nEOF",
    "cat <<EOF\nchange note: env --unset GIDEON_DISPATCH_SESSION is now blocked by shellgate\nEOF",
    "GIDEON_STATE_DIR=/tmp/scratch bin/gideon-dev dispatch run bl-1",       # legitimate isolation of the bookkeeping dir
    "GIDEON_STATE_DIR=/tmp/scratch bin/gideon-python -m pytest -q",         # does not touch bin/gideon
])
def test_allows(cmd):
    assert SG.check(cmd, fake_is_command) == []


def test_unparseable_fails_open():
    # Red when: an unclosed quote crashes the rules or blocks at random (unlexable = allow direction)
    assert SG.check("echo 'oops && pkill -f x", fake_is_command) == []


def test_every_hit_gives_a_way_out():
    # Red when: some family's block message offers no right path (the agent would only rephrase to sneak around)
    for cmd in ("HUSKY=0 git push", "git push | tail", "pkill -f x", "sleep 1 & kill $(jobs -p)",
                'echo "`foo bar`"', "rm -f ~/.local/state/gideon/onboard/asked.json",
                "unset GIDEON_DISPATCH_SESSION"):
        for h in SG.check(cmd, fake_is_command):
            assert "Right path" in h.message or "Remove it" in h.message, h


def test_bash_violation_uses_shellgate():
    # Red when: hooks.bash_violation is not wired to shellgate (all three CLI hooks rely on it)
    assert "shell discipline gate" in hooks.bash_violation("pkill -f pytest")
    assert hooks.bash_violation("git push origin HEAD:main") == ""


@pytest.mark.parametrize("event,payload", [
    ("pre-bash", {"session_id": "s", "tool_name": "Bash", "tool_input": {"command": "pkill -f pytest"}}),
    ("codex-pre", {"session_id": "s", "tool_name": "shell",
                   "tool_input": {"command": ["bash", "-lc", "git push 2>&1 | tail -5"]}}),
    ("qwen-pre", {"session_id": "s", "tool_name": "run_shell_command",
                  "tool_input": {"command": "HUSKY=0 git push"}}),
])
def test_three_cli_hooks_block_with_same_criterion(event, payload, monkeypatch, capsys, tmp_path):
    # Red when: some CLI hook does not go through bash_violation (Claude / Codex / Qwen rules diverge)
    monkeypatch.setattr(hooks.C, "REPO_ROOT", tmp_path)          # blocks are recorded in the ledger; keep it out of the real repo
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert hooks.main(event) == 2
    assert "shell discipline gate" in capsys.readouterr().err


def test_three_cli_hooks_allow_normal(monkeypatch, capsys, tmp_path):
    # Red when: a normal push is falsely blocked by any CLI hook
    for event, ti in (("pre-bash", {"command": "git push origin HEAD:main"}),
                      ("codex-pre", {"command": ["bash", "-lc", "git push origin HEAD:main"]}),
                      ("qwen-pre", {"command": "git push origin HEAD:main"})):
        payload = {"session_id": "s", "cwd": str(tmp_path), "tool_name": "run_shell_command", "tool_input": ti}
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        assert hooks.main(event) == 0, (event, capsys.readouterr().err)
