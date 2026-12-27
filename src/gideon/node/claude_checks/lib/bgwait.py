# -*- coding: utf-8 -*-
"""bgwait — wait in the foreground for a background task (background Bash / Agent); if the end cannot be read reliably, keep waiting or report cannot-tell.
Taken over from dev-harness, rules unchanged; see docs/design/claude-checks.md.
"""
from __future__ import annotations

import glob
import os
import re
import tempfile
from typing import Dict, Iterable, List, Optional, Tuple

#: Exit codes: finished (whatever the task's own rc) / usage error or file not found / still running at the deadline (run again)
RC_DONE, RC_USAGE, RC_STILL_RUNNING = 0, 2, 3
DEFAULT_MAX_S = 100
MAX_MAX_S = 570
POLL_S = 2.0
#: Read this many bytes from the file end to find the closing line (always last)
TAIL_BYTES = 64 * 1024
#: Without a closing line, "nobody has it open" must hold this many rounds in a row (a fresh task may not have opened the file yet)
GONE_POLLS = 2
TMPDIR_ENV = "CLAUDE_CODE_TMPDIR"

_TRAILER_RE = re.compile(r"^\[(?:exited with code (-?\d+|unknown)|(killed))\]$")
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")


def parse_trailer(tail: str) -> Optional[Dict[str, object]]:
    """File tail → the harness closing line (pure): `{"state": "exited"|"killed", "rc": int|None}`; none → None.

    Only the **last non-empty line** being exactly a closing line counts (the harness always writes it last); pytest's `[100%]` and the like do not."""
    lines = [ln for ln in (tail or "").splitlines() if ln.strip()]
    if not lines:
        return None
    m = _TRAILER_RE.match(lines[-1].strip())
    if not m:
        return None
    if m.group(2):
        return {"state": "killed", "rc": None}
    rc = m.group(1)
    return {"state": "exited", "rc": None if rc == "unknown" else int(rc)}


def strip_trailer(tail: str) -> str:
    """Output without the closing line (for humans to see the tail). Pure."""
    if parse_trailer(tail) is None:
        return tail
    body = (tail or "").rstrip("\n")
    return body[:body.rfind("\n") + 1] if "\n" in body else ""


def is_task_id(s: str) -> bool:
    return bool(_TASK_ID_RE.match(s or ""))


def clamp_max_s(v: Optional[float]) -> float:
    """Max wait per call (seconds): not given → `DEFAULT_MAX_S`; clamped to [1, MAX_MAX_S]. Pure."""
    if v is None:
        return float(DEFAULT_MAX_S)
    return float(min(max(1.0, float(v)), MAX_MAX_S))


def task_roots(env, uid: int, tmpdir: str) -> List[str]:
    """Candidate roots where the harness puts task output (pure; deduped, order kept): `claude-<uid>` under each temp root;
    `CLAUDE_CODE_TMPDIR`, if set, is one itself too (that layout is untested; one more place does no harm)."""
    out: List[str] = []
    custom = env.get(TMPDIR_ENV) or ""
    for b in (custom, "/tmp", "/private/tmp", tmpdir or ""):
        if b and os.path.join(b, "claude-%d" % uid) not in out:
            out.append(os.path.join(b, "claude-%d" % uid))
    if custom and custom not in out:
        out.append(custom)
    return out


def find_output(task_id: str, roots: Iterable[str]) -> List[str]:
    """task id → output files (newest mtime first; deduped by realpath). Ill-shaped id → []."""
    if not is_task_id(task_id):
        return []
    seen, hits = set(), []
    for r in roots:
        for p in glob.glob(os.path.join(glob.escape(r), "*", "*", "tasks", task_id + ".output")):
            rp = os.path.realpath(p)
            if rp not in seen:
                seen.add(rp)
                hits.append(p)
    return sorted(hits, key=lambda p: -_mtime(p))


def _mtime(p: str) -> float:
    try:
        return os.path.getmtime(p)
    except OSError:
        return 0.0


def default_roots() -> List[str]:
    return task_roots(os.environ, os.getuid(), tempfile.gettempdir())


def read_tail(path: str, nbytes: int = TAIL_BYTES) -> str:
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size > nbytes:
                f.seek(size - nbytes)
                f.readline()
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def is_held(path: str) -> Optional[bool]:
    """Does any process have this file open (`lsof`); cannot tell (no lsof / error / unreadable output) → None.
    ⚠ rc is also 1 when a file errors (same as "nobody has it open") ⇒ `-w` suppresses unrelated WARNINGs, any stderr text = cannot tell."""
    import shutil
    import subprocess
    if not os.path.lexists(path):
        return False
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"
    try:
        p = subprocess.run([lsof, "-w", "-F", "n", "--", path], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode not in (0, 1) or (p.stderr or "").strip():
        return None
    names = [ln[1:] for ln in (p.stdout or "").splitlines() if ln.startswith("n")]
    if any(os.path.realpath(n) != os.path.realpath(path) for n in names):
        return None
    if p.returncode == 0 and not names:
        return None
    return bool(names)


def pids_holding(path: str) -> List[int]:
    """pids with this file open (for humans and `killtree` only; best effort, cannot list → [])."""
    import subprocess
    try:
        p = subprocess.run(["lsof", "-w", "-t", "--", path], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=30)
    except (OSError, subprocess.SubprocessError):
        return []
    return sorted({int(x) for x in (p.stdout or "").split() if x.isdigit()})


def wait(path: str, *, max_s: float, poll_s: float = POLL_S, clock=None, sleep=None,
         probe=None, tail_reader=None, pids=None) -> Dict[str, object]:
    """Wait until finished or the deadline → `{"done": bool, "state": "exited"|"killed"|"writer-gone"|"running", "rc": int|None,
    "waited_s": float, "pids": [pid], "tail": str}`. `clock`/`sleep`/`probe`/`tail_reader`/`pids` are injectable for tests."""
    import time
    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    probe = probe or is_held
    tail_reader = tail_reader or read_tail
    pids = pids or pids_holding
    t0 = clock()
    gone = 0
    while True:
        tail = tail_reader(path)
        tr = parse_trailer(tail)
        if tr is not None:
            return {"done": True, "state": tr["state"], "rc": tr["rc"], "waited_s": clock() - t0,
                    "pids": [], "tail": strip_trailer(tail)}
        gone = gone + 1 if probe(path) is False else 0
        if gone >= GONE_POLLS:
            return {"done": True, "state": "writer-gone", "rc": None, "waited_s": clock() - t0,
                    "pids": [], "tail": tail}
        if clock() - t0 >= max_s:
            return {"done": False, "state": "running", "rc": None, "waited_s": clock() - t0,
                    "pids": pids(path), "tail": tail}
        sleep(poll_s)


# ══════════════════════════ Agent tasks (rules in the module header "Agent tasks") ══════════════════════════

#: Sub-agent transcript the symlink points to: `<projects>/<key>/<session id>/subagents/agent-<agent id>.jsonl`
_AGENT_TRANSCRIPT_RE = re.compile(r"^(?P<session_dir>.+)/subagents/agent-(?P<id>[A-Za-z0-9_-]{4,64})\.jsonl$")
_NOTE_ID_RE = re.compile(r"<task-id>([^<]*)</task-id>")
_NOTE_STATUS_RE = re.compile(r"<status>([^<]*)</status>")
#: Chunk size for reading the main transcript (may be tens of MB; read to the end each round, chunk by chunk, bounded memory)
NOTE_CHUNK_BYTES = 1 << 20
#: Lines longer than this are skipped whole: notification lines carry the agent's last text (`<result>`), tens of KB is common, never this big;
#: longer ones are large attachments / request snapshots, never notifications
NOTE_MAX_LINE_BYTES = 8 << 20
#: Shown to humans when the agent's last words were not found
NO_AGENT_TEXT = "(nothing it said at the tail of the transcript)"


def agent_paths(real_path: str) -> Optional[Dict[str, str]]:
    """**realpath** of an output file → the Agent task's files on disk (pure); not a sub-agent transcript → None.

    `{"agent_id", "transcript", "meta": agent-<id>.meta.json in the same directory, "main": <session dir>.jsonl}`."""
    m = _AGENT_TRANSCRIPT_RE.match(real_path or "")
    if not m:
        return None
    t = m.group(0)
    return {"agent_id": m.group("id"), "transcript": t, "meta": t[: -len(".jsonl")] + ".meta.json",
            "main": m.group("session_dir") + ".jsonl"}


def _iso_ts(s: str) -> Optional[float]:
    """`2026-11-21T00:15:20.957Z` → epoch seconds; unrecognised → None."""
    import datetime
    try:
        return datetime.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def notifications(lines: Iterable, task_id: str) -> List[Tuple[float, str]]:
    """Main transcript lines → completion notices for this task id `[(epoch seconds, status)]` (pure, in order of appearance).

    Only `type: queue-operation` + `operation: enqueue` with content `<task-notification>` and `<task-id>` literally equal to it
    (delivery of the same notice also has `remove` / `dequeue`, do not count twice; other ids and ordinary prompts do not count). Unreadable time → dropped."""
    import json
    out: List[Tuple[float, str]] = []
    needle = task_id.encode("utf-8")
    for ln in lines or ():
        if isinstance(ln, bytes):
            if needle not in ln:                       # filter by bytes first: a round may be MBs of transcript, do not decode line by line
                continue
            ln = ln.decode("utf-8", "replace")
        if task_id not in ln:
            continue
        try:
            rec = json.loads(ln)
        except (TypeError, ValueError):
            continue
        if not isinstance(rec, dict) or rec.get("type") != "queue-operation" or rec.get("operation") != "enqueue":
            continue
        content = rec.get("content")
        if not isinstance(content, str) or "<task-notification>" not in content:
            continue
        mid, mst = _NOTE_ID_RE.search(content), _NOTE_STATUS_RE.search(content)
        ts = _iso_ts(rec.get("timestamp"))
        if mid and mid.group(1).strip() == task_id and mst and ts is not None:
            out.append((ts, mst.group(1).strip().lower() or "?"))
    return out


def agent_state(meta: Optional[Dict[str, object]], meta_mtime: Optional[float],
                notes: List[Tuple[float, str]]) -> Optional[str]:
    """Has this agent round ended (pure): still running → None; ended → status string.

    · a terminal notice after the last meta rewrite (compare in ms: notice time is ms only, ⛔ never compare with ns mtime directly) → its status
      (`completed` / `killed` / `failed` / …);
    · else meta has `finished: true` → `finished`;
    · neither → None. No meta (`meta_mtime is None`) → any notice counts (cannot tell where the round began, err towards "ended")."""
    since = None if meta_mtime is None else int(meta_mtime * 1000) / 1000.0
    current = [st for ts, st in notes if since is None or int(ts * 1000) / 1000.0 >= since]
    if current:
        return current[-1]
    if isinstance(meta, dict) and meta.get("finished") is True:
        return "finished"
    return None


def agent_last_text(tail: str) -> str:
    """Sub-agent transcript tail → the last thing it said (pure; to show the result). Unrecognised → `NO_AGENT_TEXT`."""
    import json
    for ln in reversed((tail or "").splitlines()):
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        msg = rec.get("message") if isinstance(rec, dict) and rec.get("type") == "assistant" else None
        content = msg.get("content") if isinstance(msg, dict) else None
        texts = [c.get("text") for c in content or () if isinstance(c, dict) and c.get("type") == "text"
                 and isinstance(c.get("text"), str) and c.get("text").strip()] if isinstance(content, list) else []
        if texts:
            return "\n".join(texts)
    return NO_AGENT_TEXT


class NoteReader:
    """Incremental reader of the main transcript: each round reads only **whole lines** written since the last (tens of MB, no rescans), up to the end,
    in `chunk`-byte blocks; lines across blocks are joined, lines over `max_line` skipped whole (bounded memory). An unfinished last line stays for next round.
    Unreadable → nothing added this round."""

    def __init__(self, path: str, task_id: str, chunk: int = NOTE_CHUNK_BYTES, max_line: int = NOTE_MAX_LINE_BYTES):
        self.path, self.task_id, self.chunk, self.max_line = path, task_id, chunk, max_line
        self.offset, self.notes = 0, []

    def poll(self) -> List[Tuple[float, str]]:
        try:
            size = os.path.getsize(self.path)
            if size < self.offset:                     # truncated / replaced → read from the start
                self.offset, self.notes = 0, []
            with open(self.path, "rb") as fh:
                fh.seek(self.offset)
                pos, pending = self.offset, b""
                while pos < size:
                    buf = fh.read(min(self.chunk, size - pos))
                    if not buf:
                        break
                    pos += len(buf)
                    data = pending + buf
                    cut = data.rfind(b"\n")
                    if cut < 0:
                        if len(data) > self.max_line:  # over-long line (big attachment): drop what was read, its remainder up to newline is skipped as a bad line
                            self.offset, pending = pos, b""
                        else:
                            pending = data
                        continue
                    self.notes = self.notes + notifications(data[:cut].splitlines(), self.task_id)
                    pending = data[cut + 1:]
                    self.offset = pos - len(pending)
        except OSError:
            pass
        return self.notes


def _read_meta(path: str) -> Tuple[Optional[Dict[str, object]], Optional[float]]:
    import json
    try:
        mtime = os.path.getmtime(path)
        with open(path, encoding="utf-8", errors="replace") as fh:
            meta = json.load(fh)
    except (OSError, ValueError):
        return None, None
    return (meta, mtime) if isinstance(meta, dict) else (None, None)


def wait_agent(paths: Dict[str, str], *, max_s: float, poll_s: float = POLL_S, clock=None, sleep=None,
               meta_reader=None, note_reader=None, tail_reader=None) -> Dict[str, object]:
    """Agent task: wait until this round ends or the deadline → same shape as `wait` (`pids` always []) + `"kind": "agent"`; `tail` = its last words.

    Neither meta nor main transcript exists → `{"done": False, "state": "unjudgeable"}` (returns at once, ⛔ no empty waiting)."""
    import time
    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    meta_reader = meta_reader or _read_meta
    note_reader = note_reader or NoteReader(paths["main"], paths["agent_id"]).poll
    tail_reader = tail_reader or read_tail
    t0 = clock()

    def res(done: bool, state: str) -> Dict[str, object]:
        return {"done": done, "state": state, "rc": None, "waited_s": clock() - t0, "pids": [], "kind": "agent",
                "tail": agent_last_text(tail_reader(paths["transcript"])) if state != "unjudgeable" else ""}

    if not os.path.lexists(paths["meta"]) and not os.path.lexists(paths["main"]):
        return res(False, "unjudgeable")
    while True:
        meta, mtime = meta_reader(paths["meta"])
        st = agent_state(meta, mtime, note_reader())
        if st is not None:
            return res(True, st)
        if clock() - t0 >= max_s:
            return res(False, "running")
        sleep(poll_s)


def wait_any(path: str, *, max_s: float) -> Dict[str, object]:
    """CLI entry: output file (realpath) is a sub-agent transcript → `wait_agent`; else `wait` as background shell (result has `"kind": "shell"`)."""
    ap = agent_paths(os.path.realpath(path))
    if ap:
        return wait_agent(ap, max_s=max_s)
    return dict(wait(path, max_s=max_s), kind="shell")


def command_for(task_id: str, max_s: int = 540) -> str:
    """The line for gate texts (copy verbatim; the Bash timeout must be set to 600000 too)."""
    return "%s %s --max-s %d" % (tool("bg-wait"), task_id, max_s)


def tool(name: str) -> str:
    """Absolute path of a small tool installed with the checks (not on PATH; ⛔ no realpath: stay under `current/` so it survives upgrades)."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "bin", name)
