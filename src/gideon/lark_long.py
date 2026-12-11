# -*- coding: utf-8 -*-
"""Lark long-message continuation: a message that does not fit is never truncated - the first message carries the
first part (conclusion first) and the rest continue in order in a thread under it.

Design decision: applies to every reply or push from Elsa or the system bot that exceeds one message.

- `split(text)`: <= `PART_CHARS` stays one part; otherwise split by paragraph (blank line) > line > sentence
  punctuation, each part <= `PART_BODY`. Over-long tables split by rows with the header repeated in each part;
  split code blocks get their fences closed/reopened; `[text](link)` is never split; `BREAK` is a forced split point
  requested by the caller (keeps a confirmation echo in one part). Joining the parts gives back the original (plus
  repeated headers / fences, minus whitespace between parts).
- `label(parts)`: the first part gets "〔没发完:后面还有 m 段…〕" ("not finished, m more parts"; placed before a
  folded "细节:" section, never hidden inside it); part k starts with "〔续 k/m〕". Labels are family-facing Chinese.
- `Ledger`: each part is recorded as pending before sending and with its message_id after
  (`<state dir>/feishu/long_parts/`, named by key + all part contents). On retry, sent parts are skipped; a part with
  an unknown outcome is resent with the same uuid only within Lark's uuid dedup window (1 hour, with margin
  `UUID_SAFE_S`); past the window it is never resent (raises `Stale`, the caller records unknown). A definite
  rejection (`api=True`) = not sent: pending is cleared and it is sent normally next time.
Sending lives in `connectors/feishu.py::Feishu.thread_parts`; push splitting in `notifyfeishu.deliver`; design doc
`docs/design/lark-long.md`.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path

PART_CHARS = 4000          # max chars per message (formerly feishu.MAX_TEXT, which truncated; now the rest is continued)
LABEL_ROOM = 60            # chars reserved for the "续 k/m" / "没发完" (cont. / not finished) labels
PART_BODY = PART_CHARS - LABEL_ROOM
MIN_PART = 300             # floor for the caller-computed part capacity (avoid a pile of fragments)
BREAK = "\n\f\n"           # forced split point (form feed, never in normal text); becomes a blank line when not split
UUID_SAFE_S = 50 * 60      # Lark dedups the same uuid within 1 hour; unknown-outcome parts older than 50 minutes are never resent with the old uuid
KEEP_S = 7 * 86400         # ledger retention: 7 days

_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")      # same as lark_render (consistent table detection)
_LINK = re.compile(r"\[[^\]\n]+\]\(https?://[^)\s]+\)")
# Chinese markers / punctuation in family-facing text (Chinese by design).
_DETAIL = re.compile(r"^\s*(细节|详情)\s*[::]")
# split points for long lines, highest priority first: item separator (deals detail lines "  •") > sentence end > clause > space
_TIERS = (("  •", "  "), ("。", "!", "?", "!", "?"), (";", ";", ",", ",", "、"), (" ",))


class Unclear(RuntimeError):
    """Unknown whether this part was sent (no message_id returned, etc.): the caller records unknown."""


class Stale(Unclear):
    """This part had an unknown outcome and the dedup window has passed: never resend (could duplicate); the caller records unknown."""


def more_note(m: int) -> str:
    # family-facing label
    return f"〔没发完:后面还有 {m} 段,接着发在这条消息的话题里〕"


def cont_head(k: int, m: int) -> str:
    return f"〔续 {k}/{m}〕"


def split(text: str, limit: int = PART_BODY, whole: int = PART_CHARS) -> list[str]:
    """-> raw parts (unlabelled). Total <= whole stays one part (BREAK becomes a blank line); otherwise each part <= limit."""
    t = text or ""
    flat = t.replace(BREAK, "\n\n")
    if len(flat) <= max(whole, MIN_PART):
        return [flat]
    limit = max(limit, MIN_PART)
    parts: list[str] = []
    for sec in t.split(BREAK):
        parts += _pack(_units(sec), limit)
    return parts or [flat]


def label(parts: list[str]) -> list[str]:
    """Label the parts: "没发完" notice on the first, "续 k/m" on part k. A single part is returned unchanged."""
    m = len(parts) - 1
    if m <= 0:
        return list(parts)
    return [with_more(parts[0], m)] + [f"{cont_head(k, m)}\n{p}" for k, p in enumerate(parts[1:], 1)]


def with_more(first: str, m: int) -> str:
    """Append the "没发完" notice to the first part; if it has a "细节:" (details) line (rendered as a collapsed panel), put the notice before it."""
    lines = first.split("\n")
    i, fence = None, False
    for n, ln in enumerate(lines):          # "细节:" inside a code block does not count (never insert the notice into code)
        if ln.strip().startswith("```"):
            fence = not fence
        elif not fence and _DETAIL.match(ln):
            i = n
            break
    if i is None:
        return f"{first}\n\n{more_note(m)}"
    return "\n".join(lines[:i] + [more_note(m), ""] + lines[i:])


# ---------------------------------------------------------------- splitting

def _units(text: str) -> list[tuple[str, str]]:
    """-> [(kind, raw)]: code (whole fenced block) / table (header + separator + rows) / blank / line."""
    lines = text.split("\n")
    out: list[tuple[str, str]] = []
    i = 0
    while i < len(lines):
        ln = lines[i]
        if ln.strip().startswith("```"):
            j = i + 1
            while j < len(lines) and not lines[j].strip().startswith("```"):
                j += 1
            out.append(("code", "\n".join(lines[i:j + 1])))
            i = j + 1
            continue
        if "|" in ln and i + 1 < len(lines) and "|" in lines[i + 1] and _TABLE_SEP.match(lines[i + 1]):
            j = i + 2
            while j < len(lines) and "|" in lines[j] and lines[j].strip():
                j += 1
            out.append(("table", "\n".join(lines[i:j])))
            i = j
            continue
        out.append(("blank" if not ln.strip() else "line", ln))
        i += 1
    return out


def _size(us: list[tuple[str, str]]) -> int:
    return sum(len(t) for _, t in us) + max(len(us) - 1, 0)


def _pack(units: list[tuple[str, str]], limit: int) -> list[str]:
    parts: list[str] = []

    def flush(us: list[tuple[str, str]]) -> None:
        while us and us[0][0] == "blank":
            us = us[1:]
        while us and us[-1][0] == "blank":
            us = us[:-1]
        if us:
            parts.append("\n".join(t for _, t in us))

    cur: list[tuple[str, str]] = []
    for kind, t in units:
        if len(t) > limit:
            # cut an over-long unit to fill the rest of the current part first (so the first part is not just a one-line conclusion)
            room = limit - _size(cur) - 1 if cur else limit
            pieces = _cut(kind, t, limit, room) if cur and room >= limit // 4 else []
            if pieces and len(pieces[0]) <= room:
                cur.append((kind, pieces[0]))
                pieces = pieces[1:]
            else:
                pieces = _cut(kind, t, limit, None)
            flush(cur)
            parts.extend(pieces[:-1])
            cur = [(kind, pieces[-1])] if pieces else []
            continue
        if cur and _size(cur) + 1 + len(t) > limit:
            # prefer a paragraph boundary (last blank line) if the first half fills at least half the capacity; otherwise break before this line
            cut = next((i for i in range(len(cur) - 1, 0, -1) if cur[i][0] == "blank" and _size(cur[:i]) >= limit // 2), None)
            if cut is None:
                flush(cur)
                cur = []
            else:
                flush(cur[:cut])
                cur = cur[cut + 1:]
                if cur and _size(cur) + 1 + len(t) > limit:
                    flush(cur)
                    cur = []
        if not cur and kind == "blank":
            continue
        cur.append((kind, t))
    flush(cur)
    return parts


def _greedy(lines: list[str], room: int, first: int | None = None, keep_ws: bool = False) -> list[list[str]]:
    """Lines -> groups each totalling <= room (first group <= first); a line that fits the next group moves there whole,
    a line too long for any group is split at punctuation. Blank lines are kept (never dropped inside code);
    keep_ws=True (code) never strips whitespace around split points."""
    groups: list[list[str]] = []
    cur: list[str] = []

    def cap() -> int:
        return first if (first is not None and not groups) else room

    for ln in lines:
        if not ln:
            if cur and len("\n".join(cur)) + 1 > cap():
                groups.append(cur)
                cur = []
            cur.append(ln)
            continue
        rest = ln
        while rest:
            c = cap()
            used = len("\n".join(cur)) + 1 if cur else 0
            if used + len(rest) <= c:
                cur.append(rest)
                break
            space = c - used
            if cur and (len(rest) <= room or space < MIN_PART // 2):
                groups.append(cur)               # move the whole line (or next chunk) to the next group
                cur = []
                continue
            i = _best_cut(rest, max(space, 1))
            if i == 0:                           # starts with a link that does not fit: move it whole; hard-cut only if a whole group cannot hold it
                if cur or (first is not None and not groups):
                    groups.append(cur)
                    cur = []
                    continue
                i = max(space, 1)
            head, rest = (rest[:i], rest[i:]) if keep_ws else (rest[:i].rstrip(), rest[i:].lstrip())
            if head:
                cur.append(head)
            groups.append(cur)
            cur = []
    if cur:
        groups.append(cur)
    return [g for g in groups if any(x for x in g) or (g and keep_ws)]


def _cut(kind: str, t: str, limit: int, first: int | None) -> list[str]:
    """Over-long unit -> chunks (first chunk <= first if possible; otherwise the caller starts a new part and re-splits)."""
    lines = t.split("\n")
    if kind == "table" and len(lines) > 2:
        head = "\n".join(lines[:2])
        if len(head) <= limit // 2:          # small header: split by rows, repeat the header in each chunk
            f = first - len(head) - 1 if first is not None else None
            return [head + "\n" + "\n".join(g) for g in
                    _greedy(lines[2:], limit - len(head) - 1, f if f is None or f >= MIN_PART // 2 else None)]
    if kind == "code" and len(lines) >= 2:
        opener = lines[0].strip()
        closed = lines[-1].strip().startswith("```")
        inner = lines[1:-1] if closed else lines[1:]
        room = limit - len(opener) - 5
        if room >= MIN_PART // 2:            # each chunk closes / reopens its own fence
            f = first - len(opener) - 5 if first is not None else None
            return [opener + "\n" + "\n".join(g) + "\n```" for g in
                    _greedy(inner, room, f if f is None or f >= MIN_PART // 2 else None, keep_ws=True)]
    return ["\n".join(g) for g in _greedy(lines, limit, first)]


def _best_cut(s: str, limit: int) -> int:
    """Split point i (s[:i] is the earlier chunk): the highest-priority, latest point in [limit*0.6, limit], never inside [text](link)."""
    spans = [(m.start(), m.end()) for m in _LINK.finditer(s)]

    def inside(i: int):
        return next(((a, b) for a, b in spans if a < i < b), None)

    lo = max(1, int(limit * 0.6))
    for marks in _TIERS:
        for i in range(limit, lo - 1, -1):
            hit = any(s.startswith(mk, i) for mk in marks) if marks[0].startswith(" ") else s[i - 1] in marks
            if hit and not inside(i):
                return i
    sp = inside(limit)
    if sp:
        return sp[0]                       # move the whole link to the next chunk (0 = the chunk starts with it, the caller starts a new one)
    return limit


# ---------------------------------------------------------------- ledger (no duplicates on retry)

def default_dir() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "feishu" / "long_parts"


class Ledger:
    """Send ledger of one long message `{sent: {idx: {message_id, thread_id, msg_type}}, pending: {idx: first attempt time}, rejected: {idx: [formats]}}`.
    Every change re-reads and writes under a file lock (two processes sending the same message must not overwrite each
    other); I/O failures never block sending (worst case falls back to Lark uuid dedup alone)."""

    def __init__(self, root: Path, key: str, parts: list[str], now=time.time):
        h = hashlib.sha256((key + "\0" + "\0".join(parts)).encode()).hexdigest()[:32]
        self.root, self.now, self.key, self.n = Path(root), now, key[:200], len(parts)
        self.path, self.lock = self.root / f"{h}.json", self.root / f"{h}.lock"
        self._depth = 0                         # re-entrancy for the same instance (send records a rejected format while run holds the lock)

    def _read(self) -> dict:
        try:
            d = json.loads(self.path.read_text())
        except (OSError, ValueError):
            d = None
        if not isinstance(d, dict) or not all(isinstance(d.get(x), dict) for x in ("sent", "pending")):
            d = {"key": self.key, "n": self.n, "at": int(self.now()), "sent": {}, "pending": {}}
        for x in ("rejected", "unclear"):
            if not isinstance(d.get(x), dict):
                d[x] = {}
        return d

    @contextmanager
    def _locked(self):
        if self._depth:
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
            return
        f = None
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            f = open(self.lock, "a")
            fcntl.flock(f, fcntl.LOCK_EX)
        except OSError:
            pass                                  # if the lock fails, send anyway (uuid dedup only)
        self._depth = 1
        try:
            yield
        finally:
            self._depth = 0
            if f is not None:
                f.close()

    def _mutate(self, fn):
        with self._locked():
            d = self._read()
            out = fn(d)
            try:
                new = not self.path.exists()
                tmp = self.path.with_suffix(f".{os.getpid()}.tmp")
                tmp.write_text(json.dumps(d, ensure_ascii=False))
                os.replace(tmp, self.path)
                if new:
                    self._prune()
            except OSError:
                pass
            return out

    def sent(self, idx: int) -> dict | None:
        return self._read()["sent"].get(str(idx))

    def rejected(self, idx: int) -> set:
        """Formats Lark definitely rejected for this part (card / interactive / post / text): skipped on retry, never switched back to (another uuid, possible duplicate)."""
        return set(self._read()["rejected"].get(str(idx)) or ())

    def reject(self, idx: int, fmt: str) -> None:
        self._add("rejected", idx, fmt)

    def unclear(self, idx: int) -> set:
        """Formats sent for this part with unknown outcome: if the same format (same uuid) is later rejected, do not downgrade (the earlier one may have arrived; another format = another uuid = duplicate)."""
        return set(self._read()["unclear"].get(str(idx)) or ())

    def mark_unclear(self, idx: int, fmt: str) -> None:
        self._add("unclear", idx, fmt)

    def _add(self, field: str, idx: int, fmt: str) -> None:
        def f(d):
            got = d[field].setdefault(str(idx), [])
            if fmt not in got:
                got.append(fmt)
        self._mutate(f)

    def run(self, idx: int, send) -> dict:
        """Send part idx (send() -> {message_id, ...}); already sent -> return the record. Previously unknown and past the
        dedup window -> raise Stale; no message_id this time -> raise Unclear (pending kept). A definite rejection
        clears pending only if there was no earlier unknown attempt. The lock is held from claim to result so two
        processes never send the same part or clear each other's unknown records."""
        with self._locked():
            return self._run(idx, send)

    def _run(self, idx: int, send) -> dict:
        k = str(idx)

        def begin(d):
            if k in d["sent"]:
                return "sent", d["sent"][k]
            first = d["pending"].get(k)
            if first is not None and self.now() - float(first) > UUID_SAFE_S:
                return "stale", None
            d["pending"][k] = first if first is not None else self.now()
            return "go", first
        st, v = self._mutate(begin)
        if st == "sent":
            return v
        if st == "stale":
            raise Stale(f"part {idx + 1}: previous send outcome unknown and the Lark dedup window has passed; not resending")
        try:
            r = send()
        except Exception as e:
            if getattr(e, "api", False) and v is None:   # definite rejection with no earlier unknown attempt = not sent: send normally next time
                self._mutate(lambda d: d["pending"].pop(k, None))
            raise
        if not r.get("message_id"):
            raise Unclear(f"part {idx + 1}: send returned no message_id, outcome unknown")
        rec = {"message_id": r["message_id"], "thread_id": r.get("thread_id", ""), "msg_type": r.get("msg_type", "")}

        def done(d):
            d["sent"][k] = rec
            d["pending"].pop(k, None)
        self._mutate(done)
        return rec

    def _prune(self) -> None:
        cut = self.now() - KEEP_S
        for p in list(self.root.glob("*.json")) + list(self.root.glob("*.lock")):
            try:
                if p not in (self.path, self.lock) and p.stat().st_mtime < cut:
                    p.unlink()
            except OSError:
                pass
