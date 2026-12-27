# -*- coding: utf-8 -*-
"""procowner —— which agent / session started a process (outer shell command string ↔ Bash calls in transcripts).
bl-ca444dc9 took over maintenance from dev-harness (a836e90a), criteria unchanged; manual: docs/design/claude-checks.md.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sys
import time
from datetime import datetime
from typing import NamedTuple, Optional

_LIB = os.path.dirname(os.path.realpath(__file__))
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

import procread  # stdlib only, ctypes imported lazily (hot path, see its header note)

MINE = "mine"
OTHER_AGENT = "other-agent"            # another agent **still running** in the same session (main session or subagent)
OTHER_AGENT_DONE = "other-agent-done"  # another agent of the same session that has ended / whose claude process is gone → debris
OTHER_SESSION = "other-session"        # another **live** claude process (another session / another pod)
UNKNOWN = "unknown"

#: Only these two block (single source of truth for the criteria; gate and tests both reference it).
FOREIGN = frozenset({OTHER_AGENT, OTHER_SESSION})

SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
WRAPPER_MARK = "/shell-snapshots/snapshot-"
EVAL_MARK = "&& eval "

#: A Bash call in a transcript counts as "the one that started it" only if its time ≤ outer zsh start time + this many seconds.
#: tool_use is written to disk before the PreToolUse hook runs (measured locally: write → outer zsh start 0.1~1.1s),
#: so slack only needs to cover `ps` etime's whole-second rounding + ordering of the two timestamps, ⛔ do not enlarge: larger = the same command
#: run by someone else **after the start** also becomes a candidate (dev-review R1: at the old 5s, the same command 4~7s later flipped the attribution).
START_SLACK_S = 2.0
#: Another agent also ran the **identical** command within this many seconds of "the latest one" → indistinguishable, cannot judge (allow).
#: Must be far larger than START_SLACK_S + hook latency (write → start): otherwise in the order "my call ··· someone's same command ··· my process starts"
#: theirs would be taken as "latest" without counting as ambiguous ⇒ my own process judged as someone else's (wrong both ways).
#: 30s = ample room for hook latency on a busy machine; two agents running a character-identical command within 30s cannot be told apart anyway, better allow.
AMBIGUOUS_S = 30.0
#: Time budget (s) for the attribution part (scanning transcripts). The gate's registered timeout is 10s, `ps` takes another `PID_PS_TIMEOUT_S`;
#: over budget → everything left is "cannot judge" (allow + record), ⛔ do not let Claude's hook timeout kill the gate without a trace.
OWNER_BUDGET_S = 3.0


class Owner(NamedTuple):
    kind: str
    agent: str = ""        # "main" / "agent-<id>" / ""
    label: str = ""        # for humans: "main session" / "subagent agent-xxx (general-purpose:<description>)" / …
    wrapper: int = 0       # pid of the outer zsh (0 = not found)
    command: str = ""      # command string of that Bash call
    why: str = ""          # one-line reason for cannot-judge / the tier judged


# ── small process identity criteria (pure functions) ───────────────────────────────
def _first_token(command: str) -> str:
    return (command or "").strip().split(" ", 1)[0]


def is_wrapper_command(command: str) -> bool:
    """Is the `ps` column Claude Code's Bash tool outer shell (`<shell> -c source …/shell-snapshots/…`)."""
    cmd = command or ""
    return (os.path.basename(_first_token(cmd)) in SHELLS
            and WRAPPER_MARK in cmd and EVAL_MARK in cmd)


AGENT_EXEC_NAMES = frozenset({"claude", "agy"})
_CLAUDE_INSTALL_RE = re.compile(r"(?:^|/)claude/versions/[^/]+/?$")     # native install: the version file is executed directly
JS_RUNTIME_NAMES = frozenset({"node", "nodejs", "bun", "deno"})
_JS_ENTRY_HINTS = ("claude-code", "claude_code")                        # npm install: node …/claude-code/cli.js


def _exec_is_agent(path_or_name: str) -> bool:
    tok = (path_or_name or "").strip()
    if not tok:
        return False
    return os.path.basename(tok) in AGENT_EXEC_NAMES or bool(_CLAUDE_INSTALL_RE.search(tok))


def is_claude_command(command: str) -> bool:
    """Is the `ps` column claude / agy itself (looks only at the executable and node's entry argument)."""
    toks = (command or "").split()
    if not toks:
        return False
    if _exec_is_agent(toks[0]):
        return True
    if os.path.basename(toks[0]) in JS_RUNTIME_NAMES and len(toks) > 1:
        ent = toks[1]
        return _exec_is_agent(ent) or any(h in ent.lower() for h in _JS_ENTRY_HINTS)
    return False


def command_from_script(script: str) -> Optional[str]:
    """The outer shell's `-c` script → the command it `eval`s (unquoted). Cannot extract → None."""
    if not script or WRAPPER_MARK not in script:
        return None
    i = script.find(EVAL_MARK)
    if i < 0:
        return None
    lex = shlex.shlex(script[i + len(EVAL_MARK):], posix=True)
    lex.whitespace_split = True
    lex.commenters = ""
    try:
        tok = lex.get_token()
    except ValueError:
        return None
    return tok if tok else None


def command_from_argv(argv) -> Optional[str]:
    """Exact argv (`[shell, '-c', script]`) → that command."""
    if not argv or os.path.basename(argv[0]) not in SHELLS:
        return None
    for j, a in enumerate(argv[1:], start=1):
        if a == "-c" and j + 1 < len(argv):
            return command_from_script(argv[j + 1])
    return None


_VIS_OCTAL = re.compile(r"\\([0-3][0-7]{2})")


def command_from_ps(command: str) -> Optional[str]:
    """Fallback: decode from the `ps -ww` column (macOS shows newlines etc. as `\\012`). Used only when exact argv is unavailable."""
    cmd = command or ""
    k = cmd.find(" -c ")
    if k < 0:
        return None
    script = _VIS_OCTAL.sub(lambda m: chr(int(m.group(1), 8)), cmd[k + 4:])
    return command_from_script(script)


# ── exact argv (kernel) ──────────────────────────────────────────────────────────
#: Only one way to read it: `procread.argv` (linux `/proc/<pid>/cmdline`, macOS `KERN_PROCARGS2`; folded in under bk-xxxxxxxx,
#: before that there was an own sysctl + header parsing here). ⛔ Do not write another one here.


def wrapper_command(pid: int, ps_command: str) -> Optional[str]:
    """The outer shell's command: exact argv first; if argv is read but does not match the shape of the `ps` column (pid reused /
    a fake pid in a test happens to hit a real process) → distrust it, fall back to decoding the `ps` column."""
    argv = procread.argv(pid)
    if argv and os.path.basename(argv[0]) == os.path.basename(_first_token(ps_command)):
        got = command_from_argv(argv)
        if got is not None:
            return got
    return command_from_ps(ps_command)


# ── transcripts ──────────────────────────────────────────────────────────────────
class Transcript(NamedTuple):
    key: str               # "main" / "agent-<id>"
    path: str
    label: str
    finished: Optional[bool]   # `finished` in the subagent's meta.json; main session / unreadable = None


def _iso_epoch(ts) -> Optional[float]:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


_SUBAGENT_TP = re.compile(r"^(?P<sess>.+)/subagents/(?P<key>agent-[^/]+)\.jsonl$")


def main_transcript_of(transcript_path: str) -> tuple:
    """`(main session transcript path, its key if this path is itself a subagent transcript else "")`.

    The current version gives hooks a `transcript_path` pointing at the **main session** (header note of `_hooklib.resolve_transcript`); some versions may
    give the subagent's own one (`<session>/subagents/agent-<id>.jsonl`) —— then main session = `<session>.jsonl`,
    ⛔ do not treat it as the main session (a subagent reaping its own processes would all be judged "started by the main session").
    """
    tp = transcript_path or ""
    m = _SUBAGENT_TP.match(tp)
    if m:
        return m.group("sess") + ".jsonl", m.group("key")
    return tp, ""


def session_transcripts(transcript_path: str) -> list:
    """All transcripts of this session: main session + `<session>/subagents/agent-*.jsonl` (with type / description / whether ended from meta)."""
    tp, _own = main_transcript_of(transcript_path)
    if not tp.endswith(".jsonl"):
        return []
    out = []
    if os.path.isfile(tp):
        out.append(Transcript("main", tp, "main session", None))
    sub = os.path.join(tp[:-len(".jsonl")], "subagents")
    try:
        names = sorted(os.listdir(sub))
    except OSError:
        names = []
    for name in names:
        if not (name.startswith("agent-") and name.endswith(".jsonl")):
            continue
        key = name[:-len(".jsonl")]
        meta = {}
        try:
            with open(os.path.join(sub, key + ".meta.json"), encoding="utf-8") as fh:
                meta = json.load(fh) or {}
        except (OSError, ValueError):
            meta = {}
        kind = str(meta.get("agentType") or "?")
        desc = str(meta.get("description") or "").strip()
        label = "subagent %s (%s%s)" % (key, kind, ":" + desc if desc else "")
        fin = meta.get("finished")
        out.append(Transcript(key, os.path.join(sub, name), label, fin if isinstance(fin, bool) else None))
    return out


#: When reading a transcript tail to judge "has this subagent ended", read only this many final bytes (large transcripts are tens of MB).
_TAIL_BYTES = 512 * 1024


def transcript_finished(path: str) -> Optional[bool]:
    """Judge from the transcript **tail** whether this agent has ended: True = the last conversation entry is an assistant with `stop_reason=end_turn`;
    False = the last is tool_use / tool_result / a not yet finished assistant (= still running); None = cannot judge.

    ★ Why this is needed (dev-review R1): the `finished` field of meta.json **mostly does not exist** (63 of 1341 metas locally have it),
      relying on it alone ⇒ almost all debris left by ended subagents would be blocked as "someone else's running work".
    Only lines with `type ∈ {assistant, user}` (`api-request*` / `system` etc. skipped); one assistant message is split over
    several lines (knowledge card `claude-transcript-assistant-message-spans-lines`), only the **last line** carries stop_reason.
    """
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - _TAIL_BYTES))
            raw = fh.read()
    except OSError:
        return None
    for line in reversed(raw.split(b"\n")):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue                      # first line cut in the middle / bad line
        kind = obj.get("type") if isinstance(obj, dict) else None
        if kind == "user":
            return False                  # tool_result came back, still going on
        if kind != "assistant":
            continue
        msg = obj.get("message") or {}
        content = msg.get("content")
        if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_use" for b in content):
            return False
        stop = msg.get("stop_reason")
        if stop == "end_turn":
            return True
        return False if stop in (None, "tool_use") else None
    return None


def agent_finished(t: "Transcript") -> Optional[bool]:
    """Has this agent ended: a boolean in meta → use it; otherwise look at the transcript tail; the main session always counts as "still there" (it is this session)."""
    if t.key == "main":
        return False
    if t.finished is not None:
        return t.finished
    return transcript_finished(t.path)


def bash_call_times(path: str, command: str) -> list:
    """Times (epoch seconds) of the `Bash` tool_use entries in this transcript whose `input.command == command`.

    Coarse filter on the JSON-encoded bytes first (large transcripts are tens of MB, parsing each line is too costly), then parse matching lines and compare literally.
    ⛔ Only **tool_use blocks**: the outer zsh line someone got from `ps` carries this command's text and sits in **your** tool_result
    (that happened: `ps` first, then kill) —— counting a substring hit as "yours" = the gate goes blind on the spot.
    The same tool_use may be written twice (`api-request-blob` echo, no timestamp) ⇒ dedup by id, take the one with a time.
    """
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return []
    needle = json.dumps(command, ensure_ascii=False).encode("utf-8")
    if needle not in data:
        return []
    seen: dict = {}
    for raw in data.split(b"\n"):
        if needle not in raw:
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        ts = _iso_epoch(obj.get("timestamp"))
        content = ((obj.get("message") or {}).get("content")) if isinstance(obj, dict) else None
        if not isinstance(content, list):
            continue
        for blk in content:
            if not (isinstance(blk, dict) and blk.get("type") == "tool_use" and blk.get("name") == "Bash"):
                continue
            if (blk.get("input") or {}).get("command") != command:
                continue
            tid = blk.get("id") or ("noid-%d" % len(seen))
            if ts is not None or tid not in seen:
                seen[tid] = ts if ts is not None else seen.get(tid)
    return sorted(t for t in seen.values() if t is not None)


# ── session context / attribution ────────────────────────────────────────────────
class Ctx(NamedTuple):
    me: str                    # "main" / "agent-<id>"
    my_claude: int             # 0 = own claude process not found
    transcripts: tuple
    now: float
    memo: dict                 # wrapper pid → Owner (do not rescan transcripts within one verdict)
    deadline: float = 0.0      # cutoff in time.monotonic(); 0 = unlimited (tests / library calls)


def me_of(payload: dict) -> str:
    aid = (payload or {}).get("agent_id") or (payload or {}).get("agentId") or ""
    if isinstance(aid, str) and aid and not ({"/", "\\"} & set(aid)) and ".." not in aid:
        return "agent-" + aid
    tp = (payload or {}).get("transcript_path") or ""
    _main, own = main_transcript_of(tp if isinstance(tp, str) else "")
    return own or "main"           # transcript_path is the subagent's own one → I am that subagent


def claude_ancestor(table: dict, pid: int) -> int:
    """pid of the first claude among `pid` itself or its ancestors; none → 0."""
    cur = int(pid)
    for _ in range(64):
        row = table.get(cur)
        if row is None:
            return 0
        if is_claude_command(row.command):
            return cur
        if row.ppid <= 1 or row.ppid == cur:
            return 0
        cur = row.ppid
    return 0


def make_ctx(payload: dict, table: dict, *, self_pid: int, now: float, deadline: float = 0.0) -> Ctx:
    tp = (payload or {}).get("transcript_path") or ""
    return Ctx(me_of(payload), claude_ancestor(table, self_pid),
               tuple(session_transcripts(tp if isinstance(tp, str) else "")), float(now), {}, float(deadline))


def find_wrapper(table: dict, pid: int) -> int:
    """Nearest Bash outer shell among `pid` itself or its ancestors; hits claude first / leaves the process table → 0."""
    cur = int(pid)
    for _ in range(64):
        row = table.get(cur)
        if row is None or is_claude_command(row.command):
            return 0
        if is_wrapper_command(row.command):
            return cur
        if row.ppid <= 1 or row.ppid == cur:
            return 0
        cur = row.ppid
    return 0


def _session_id_of(command: str) -> str:
    m = re.search(r"--(?:session-id|resume)[ =]([0-9a-f-]{8,})", command or "")
    return m.group(1) if m else ""


def owner_of(table: dict, pid: int, ctx: Ctx, *, cmd_of=wrapper_command, _depth: int = 0) -> Owner:
    """Who started `pid` (criteria in the module header). `cmd_of(wrapper_pid, ps_command)` is injectable (for tests)."""
    w = find_wrapper(table, pid)
    if not w:
        return Owner(UNKNOWN, why="not under any Claude Bash tool call")
    if w in ctx.memo:
        return ctx.memo[w]
    if ctx.deadline and time.monotonic() > ctx.deadline:
        return Owner(UNKNOWN, wrapper=w, why="over the gate's time budget, not fully judged")      # not memoized: an over-budget cannot-judge is not a conclusion
    owner = _owner_of_wrapper(table, w, ctx, cmd_of, _depth)
    ctx.memo[w] = owner
    return owner


def _nested_owner(table: dict, wc: int, ctx: Ctx, cmd_of, depth: int) -> Optional[Owner]:
    """The outer zsh hangs under **another** claude process: was that claude itself started by some Bash call (nested `claude -p`)?

    Yes → attribution follows **the call that started that claude** (things under a `claude -p` probe I started in Bash are mine;
    dev-review R1: `lib/readonlyreview.py` / `lib/auto_feature/agents.py` really start child sessions that way).
    No (top-level session: pod / the owner's tmux / another dispatch) → None = truly another session.
    """
    if depth >= 4:
        return Owner(UNKNOWN, why="claude nested too deep, cannot judge")
    parent = table[wc].ppid
    if parent <= 1 or not find_wrapper(table, parent):
        return None
    outer = owner_of(table, parent, ctx, cmd_of=cmd_of, _depth=depth + 1)
    if outer.kind == OTHER_SESSION:
        return None
    return outer._replace(why="it is under a nested claude that %s started (pid %d); %s" % (
        outer.label or "some Bash call", wc, outer.why))


def _owner_of_wrapper(table: dict, w: int, ctx: Ctx, cmd_of, depth: int = 0) -> Owner:
    row = table[w]
    cmd = cmd_of(w, row.command)
    if not cmd:
        return Owner(UNKNOWN, wrapper=w, why="cannot extract the outer shell's command string")
    wc = claude_ancestor(table, row.ppid) if row.ppid > 1 else 0
    if wc and ctx.my_claude and wc != ctx.my_claude:
        nested = _nested_owner(table, wc, ctx, cmd_of, depth)
        if nested is not None:
            return nested._replace(wrapper=w, command=cmd)
        sid = _session_id_of(table[wc].command)
        return Owner(OTHER_SESSION, label="another Claude session (claude pid %d%s)" % (
            wc, ",session " + sid if sid else ""), wrapper=w, command=cmd,
            why="it hangs under another live top-level claude process")
    start = ctx.now - row.age_s if row.age_s >= 0 else None
    calls = []
    for t in ctx.transcripts:
        for ts in bash_call_times(t.path, cmd):
            if start is None or ts <= start + START_SLACK_S:
                calls.append((ts, t))
    if not calls:
        return Owner(UNKNOWN, wrapper=w, command=cmd, why="the Bash call that started it is not in this session's transcripts")
    calls.sort(key=lambda c: c[0])
    best_ts, best = calls[-1]
    rivals = [t for ts, t in calls if t.key != best.key and best_ts - ts <= AMBIGUOUS_S]
    if rivals:
        return Owner(UNKNOWN, wrapper=w, command=cmd,
                     why="%s and %s ran the identical command within %ds, cannot tell them apart" % (best.key, rivals[-1].key, AMBIGUOUS_S))
    if best.key == ctx.me:
        return Owner(MINE, best.key, best.label, w, cmd, "the transcript shows your own Bash call started it")
    if not wc:
        return Owner(OTHER_AGENT_DONE, best.key, best.label, w, cmd,
                     "the claude process that started it is gone —— debris nobody wants")
    fin = agent_finished(best)
    if fin is True:
        return Owner(OTHER_AGENT_DONE, best.key, best.label, w, cmd, "the subagent that started it has ended")
    if fin is None:
        return Owner(UNKNOWN, best.key, best.label, w, cmd,
                     "started by %s, but cannot tell whether it is still running (meta has no finished, the transcript tail does not show it either)" % best.key)
    return Owner(OTHER_AGENT, best.key, best.label, w, cmd, "the transcript shows another **still running** agent of this session started it")
