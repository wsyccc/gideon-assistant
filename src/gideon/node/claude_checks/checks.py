# -*- coding: utf-8 -*-
"""Shell of each check: take the payload → call the rule in lib/ → produce the block message. `CHECKS[name](payload, env)` → None / (action, message).

Runs on the target machine's own python3, standard library only. ⛔ Rule exceptions are not swallowed here (run.py catches and alerts).
Verdict rules match the dev-harness ones; the ways out in the messages are ones that actually work on these machines.
"""
from __future__ import annotations

import json
import os
import re
import subprocess

DENY, WARN, BLOCK = "deny", "warn", "block"
TRANSCRIPT_CHUNK = 4 << 20


def _bash_command(data):
    if data.get("tool_name") != "Bash":
        return ""
    ti = data.get("tool_input")
    cmd = ti.get("command") if isinstance(ti, dict) else None
    return cmd if isinstance(cmd, str) else ""


def _waived(env, key):
    return env.get(key, "") not in ("", "0", "false", "False")


# ── headless: don't leave work in the background ──────────────────────────────
def sync_agent_dispatch(data, env):
    from agentdispatch import judge, waitpath
    d = judge.decide(tool_name=data.get("tool_name"), tool_input=data.get("tool_input"),
                     entrypoint=env.get("CLAUDE_CODE_ENTRYPOINT"), waived=_waived(env, judge.WAIVER_ENV),
                     wait_mode=waitpath.resolve(data, env))
    if d.action == judge.DENY:
        return DENY, d.message
    return (WARN, d.message) if d.message else None


def foreground_wait(data, env):
    from agentdispatch import judge, stopjudge, waitpath
    d = stopjudge.decide_stop(entrypoint=env.get("CLAUDE_CODE_ENTRYPOINT"), payload=data,
                              waived=_waived(env, judge.WAIVER_ENV), wait_mode=waitpath.resolve(data, env))
    if d.action == stopjudge.DENY:
        return BLOCK, d.message
    return (WARN, d.message) if d.message else None


def _ids_in_transcript(path, ids):
    """Which registered task ids appear in the subagent transcript; unreadable → None. Scans the whole file in chunks (a task may start very early)."""
    if not isinstance(path, str) or not path or not os.path.isfile(path):
        return None
    needles = {i: i.encode("utf-8") for i in ids if i and i != "?"}
    if not needles:
        return set()
    overlap = max(len(b) for b in needles.values())
    found, tail = set(), b""
    try:
        with open(path, "rb") as fh:
            while len(found) < len(needles):
                chunk = fh.read(TRANSCRIPT_CHUNK)
                if not chunk:
                    break
                buf = tail + chunk
                found |= {i for i, b in needles.items() if i not in found and b in buf}
                tail = buf[-overlap:]
    except OSError:
        return None
    return found


def subagent_bg_settled(data, env):
    from agentdispatch import judge, stopjudge, subagentstop, waitpath
    ids = [t.id for t in stopjudge.in_flight(data.get(stopjudge.TASKS_KEY))]
    d = subagentstop.decide_subagent_stop(payload=data, waived=_waived(env, judge.WAIVER_ENV),
                                          mentioned_ids=_ids_in_transcript(data.get("agent_transcript_path"), ids),
                                          wait_mode=waitpath.resolve(data, {}))  # the names in env belong to the main session
    if d.action == subagentstop.DENY:
        return BLOCK, d.message
    return (WARN, d.message) if d.message else None


# ── reaping with jobs -p ────────────────────────────────────────────────────
def orphan_background_job(data, env):
    cmd = _bash_command(data)
    if "jobs" not in cmd:
        return None
    import orphanjob
    hits = orphanjob.hits(cmd, str(data.get("cwd") or ""))
    if not hits:
        return None
    jobs = ", ".join(str(j.get("cmd")) for j in hits[0]["jobs"][:3])
    bg = ", ".join(str(b.get("what"))[:60] for b in hits[0]["bg"][:3])
    return DENY, (
        "⛔ `jobs -p` is **always empty** in Claude's Bash: this command cannot reap the background processes it starts.\n"
        "  Started in background: %s\n  Planned reap: %s\n"
        "  Why blocked: non-interactive shell without job control ⇒ `kill $(jobs -p)` degrades to a bare `kill` that kills\n"
        "  nothing, invisible in exit code and output; an endless loop keeps holding the CPU.\n"
        "  Instead: record pids in an array and trap: `PIDS=(); <command> & PIDS+=($!); trap 'kill \"${PIDS[@]}\"' EXIT`;\n"
        "  before finishing `ps -o pid=,command= -p \"${PIDS[@]}\"` should be empty. ⛔ No pids in a string (zsh doesn't word-split)."
        % (bg, jobs))


# ── backticks inside double quotes ────────────────────────────────────────────
def safe_prose_quoting(data, env):
    cmd = _bash_command(data)
    if "`" not in cmd:
        return None
    import shellprose
    hits = shellprose.suspicious_backtick_sites(cmd)
    if not hits:
        return None
    return DENY, shellprose.explain(hits, shellprose.prose_sinks_invoked(cmd),
                                    quoted_heredoc=shellprose.has_quoted_heredoc(cmd))


# ── push / commit after switching a gate off ───────────────────────────────────
SCRIPT_MAX_BYTES = 1000000
TRACKED_TIMEOUT_S = 5


def _is_tracked(path):
    """Is `path` tracked by its git repo → True / False / None (can't tell)."""
    try:
        r = subprocess.run(["git", "-C", os.path.dirname(path) or ".", "ls-files", "--error-unmatch", "--",
                            os.path.basename(path)], capture_output=True, text=True, timeout=TRACKED_TIMEOUT_S,
                           stdin=subprocess.DEVNULL)
    except Exception:
        return None
    return r.returncode == 0


def _script_file_hits(gatebypass, cmd, cwd):
    """Bypasses in script files this command would run (git-tracked repo code isn't judged; unreadable / can't tell → that file passes)."""
    out = []
    for item in gatebypass.script_paths(cmd, cwd):
        path = item["path"]
        try:
            if not os.path.isfile(path):
                continue
            with open(path, "rb") as fh:
                text = fh.read(SCRIPT_MAX_BYTES).decode("utf-8", errors="replace")
        except OSError:
            continue
        hits = gatebypass.script_hits(text, shell=bool(item.get("shell")))
        if hits and _is_tracked(os.path.realpath(path)) is False:
            out.extend(dict(h, script=path) for h in hits)
    return out


def _turned_off(h):
    where = (" (written in script `%s`, running it executes this)" % h["script"] if h.get("script") else
             " (written in program source inside the command)" if h.get("via") == "code" else "")
    if h["kind"] == "env":
        v = "" if h.get("value") in (None, "") else "=%s" % h["value"]
        sure = "" if h.get("certain") else " (value isn't a literal, but the variable only exists to switch it off)"
        return "  · `%s%s` → switches off %s %s%s" % (h["name"], v, h["gate"], sure, where)
    if h["kind"] == "no_verify":
        return "  · `%s` (git %s) → switches off %s%s" % (h["flag"], h["verb"], h["gate"], where)
    return "  · points core.hooksPath away (git %s) → switches off %s%s" % (h["verb"], h["gate"], where)


def no_gate_bypass(data, env):
    cmd = _bash_command(data)
    if not cmd.strip():
        return None
    import gatebypass
    hits = gatebypass.bypass_hits(cmd)
    hits = list(hits) + _script_file_hits(gatebypass, cmd, str(data.get("cwd") or ""))
    if not hits:
        return None
    return DENY, (
        "⛔ This command pushes / commits after **deliberately switching a check off**: not allowed (Alex's global rule, no exceptions).\n"
        "## What you switched off\n" + "\n".join(_turned_off(h) for h in hits) +
        "\n## Instead\nRun the checks; if red, fix the error itself (that is part of this delivery); if you can't, stop and tell Alex.\n"
        "⛔ Other spellings are skipping too: --no-verify / commit -n / SKIP_* / *_WARN_ONLY=1 / HUSKY=0 / core.hooksPath / GIT_CONFIG_*,\n"
        "also inside probe scripts, heredocs or subprocess arguments. Same for commits in temp repos / fixtures: drop it, let the hooks run.")


# ── killing processes ──────────────────────────────────────────────────────
PID_PS_TIMEOUT_S = 4.0


def process_identity(data, env):
    cmd = _bash_command(data)
    if not cmd.strip():
        return None
    import bgwait
    import procident
    killtree_cmd = bgwait.tool("killtree")
    hits = procident.bare_kill_by_substring(cmd)
    if hits:
        return DENY, (
            "⛔ Don't find processes **by command-line substring / name** on a shared machine: it selects everyone's, not only yours.\n"
            "## What your command does\n" + procident.describe(hits) + "\n## Instead\n"
            "1. Look first: `LC_ALL=C pgrep -fl '<substring>'` (one-off diagnosis is allowed), pick the pids that really are yours;\n"
            "2. `kill <pid>`; for ones that fork children (tests / services) → `%s <pid of that Bash call's outer shell>`;\n"
            "3. ⛔ Don't write `kill $(pgrep -f …)` or `| xargs kill`, that is the same thing.\n"
            "`until ! pgrep -f …` never ends (the looping shell matches itself); run in the foreground or wait for a file."
            % killtree_cmd)
    if not procident.kill_intents(cmd):
        return None
    import time
    import killtree
    import procowner
    table = killtree.snapshot(timeout_s=PID_PS_TIMEOUT_S)
    if table is None:
        return WARN, "[process-identity] cannot read the process table → kill-by-pid can't be judged, allowing"
    ctx = procowner.make_ctx(data, table, self_pid=os.getpid(), now=time.time(),
                             deadline=time.monotonic() + procowner.OWNER_BUDGET_S)
    pid_hits = procident.judge_pid_kills(cmd, table, lambda pid: procowner.owner_of(table, pid, ctx))
    if not pid_hits:
        return None
    return DENY, (
        "⛔ This kill would **leave orphan processes** or touches processes **you didn't start**.\n## What your command does\n"
        + procident.describe_pid_hits(pid_hits, table) + "\n## Instead\n"
        "1. Stop a test run / service you started → `%s <pid>` (whole tree + process group; try --dry-run first); the pid of that\n"
        "   Bash call's outer shell is safest (group id = its pid), or `kill -TERM -- -<its pid>`.\n"
        "2. Not yours → leave it, tell its owner. ⛔ No other spelling to get around (`kill $PID` / `$(…)` / `xargs kill`)." % killtree_cmd)


# ── pipes swallowing exit codes ──────────────────────────────────────────────
def pipe_verdict(data, env):
    cmd = _bash_command(data)
    if "|" not in cmd:
        return None
    import pipeverdict
    hits = pipeverdict.swallowed_rc(cmd)
    if not hits:
        return None
    return DENY, (
        "⛔ This pipe swallows the **verdict**: a failure would be reported as success.\n## Whose exit code this command really returns\n"
        + pipeverdict.describe(hits) + "\n## Instead (pick one)\n"
        "1. Write to a file, then take rc: `<command> > /tmp/x.log 2>&1; rc=$?; tail -40 /tmp/x.log; echo \"rc=$rc\"`;\n"
        "2. `set -o pipefail` earlier in the same string;\n"
        "3. Only want pass / fail: `if <command>; then …`, or `| grep -q <pattern>`.\n"
        "⛔ Don't judge success by eyeballing the output.")


# ── Home Assistant: read the ops notes before changing (rusty only) ─────────────
DOC_NAME = "AGENT_NOTES.md"
HA_TARGETS = ("hassio@", "/homeassistant", "nginx_proxy", "SUPERVISOR_TOKEN")
HA_HOST_RE = re.compile(r"(?<![\d.])10\.0\.1\.(?:252|253|4)(?![\d])")
HA_CONFIG_ROOT_RE = re.compile(r"""(?:^|[\s'"=:(])/config(?:/|\b)""")        # only the root path /config
MUTATING = (
    r"(^|[^\w])sudo\b", r"\btee\b", r"sed\s+-i", r"\b(cp|mv|rm|chmod|chown|truncate|mkdir|ln)\s",
    r">\s*/(homeassistant|config)\b", r"\bha\s+\w+\s+(restart|update|stop|start|install|uninstall|reload|rebuild)\b",
    r"\bvirsh\s+(attach|detach|destroy|start|shutdown|reboot|undefine|edit|define|set\w+)", r"nginx\s+-s\s+reload",
    r"\bdocker\s+exec\b", r"\bmodprobe\b", r"\bunbind\b",
    r"/services/[\w-]+/(reload|turn_on|turn_off|restart|set|start|stop|trigger|call|arm|disarm)",
    r"/config_entries/", r"mqtt/publish", r"(automation|script|core)/(reload|restart)",
)


def needs_notes(cmd):
    if not cmd or DOC_NAME in cmd:
        return False
    targets = any(t in cmd for t in HA_TARGETS) or HA_HOST_RE.search(cmd) or HA_CONFIG_ROOT_RE.search(cmd)
    return bool(targets) and any(re.search(p, cmd) for p in MUTATING)


def _read_notes_in_transcript(path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if DOC_NAME not in line:
                continue
            try:
                content = (json.loads(line).get("message") or {}).get("content")
            except (ValueError, AttributeError):
                continue
            for b in content if isinstance(content, list) else ():
                if not isinstance(b, dict) or b.get("type") != "tool_use":
                    continue
                inp = b.get("input") or {}
                key = {"Bash": "command", "Read": "file_path"}.get(b.get("name"))
                if key and DOC_NAME in str(inp.get(key, "")):
                    return True
    return False


def ha_notes_read(data, env):
    if not needs_notes(_bash_command(data)):
        return None
    path = data.get("transcript_path") or ""
    if not path or not os.path.isfile(path) or _read_notes_in_transcript(path):
        return None
    return DENY, (
        "⛔ Before changing this Home Assistant setup, the session must read the ops overview /homeassistant/AGENT_NOTES.md:\n"
        "  ssh hassio@10.0.1.252 'cat /homeassistant/AGENT_NOTES.md'\n"
        "Read it (topology / access and permissions / safe config changes / known pitfalls), then retry. If you aren't touching HA at all this is a false block: tell Alex, don't work around it.")


CHECKS = {
    "sync-agent-dispatch": sync_agent_dispatch,
    "orphan-background-job": orphan_background_job,
    "safe-prose-quoting": safe_prose_quoting,
    "no-gate-bypass": no_gate_bypass,
    "process-identity": process_identity,
    "pipe-verdict": pipe_verdict,
    "foreground-wait": foreground_wait,
    "subagent-bg-settled": subagent_bg_settled,
    "ha-notes-read": ha_notes_read,
}
