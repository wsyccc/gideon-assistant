# -*- coding: utf-8 -*-
"""Code-level **verification of evidence** cited by the system-bot investigation agent.

Previously the exit gate only checked that `evidence` was a non-empty list of strings: a model paraphrasing the card or
inventing "the log says ..." passed, and could even trigger an auto-fix. Now every evidence item must be a verifiable
citation; code checks each one, and items that do not verify are not evidence (dropped, reason sent back to the model):

- File: `{"file": "<full path actually read>", "quote": "<verbatim line from the file>", "saw": "<what it shows>"}`
  -- the file must be inside the **readable roots given to the agent** for this investigation (still inside after
  resolving symlinks), not on the deny list, a regular file, and the `quote` (>= `MIN_QUOTE` chars after whitespace
  folding) must **appear verbatim in the file** (streamed in overlapping chunks; JSON-escaped forms also accepted).
- Screenshot: `{"file": "<full image path>", "saw": "<what the image shows>"}` -- an image cannot be quoted, so we only
  check it exists in the readable roots; it counts as display evidence. Whether it counts as **file evidence for an
  auto-fix** is decided separately (`anchored`): `saw` non-empty (>= `MIN_SAW` chars), it is **the exact screenshot file
  registered by the notification** (a file entry in `anchors`; a registered directory is not enough -- evidence dirs are
  shared by several jobs and fixed filenames get overwritten by later runs), its **content hash equals the one recorded
  at notification time** (`hashes` = notify_ctx `evidence_sha`: the sender hands over this run's screenshot via
  `evidence_files`, notifyfeishu copies it to an immutable snapshot and records the hash; no hash / changed content =
  rejected), and its mtime falls within [event - `SHOT_BEFORE`, event + `SHOT_AFTER`] of the notification event time
  (`event_ts`; no event time = cannot tell which run = rejected). Otherwise a model could cite any PNG in the readable
  roots, invent its content, and trigger a fix.
- Capability result: `{"read": "<capability, e.g. web.search>", "quote": "<line from the result>", "saw": ...}` -- the
  quote must appear in the **successful result of that capability** actually given to the model this time (params,
  errors and other capabilities' results do not count).
- Verified items are rendered as `path「quote」:saw`: `saw` is the model's own interpretation and code cannot judge
  whether it matches the quote semantically, so the **verified quote** travels with it to the fixer / reply.
- Bare strings, citations of elsewhere (git output, memory, card text), invented paths, non-matching quotes -> rejected.

Substring checks only; never prints or returns file contents.
"""
from __future__ import annotations

import codecs
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

MIN_QUOTE = 6                    # minimum quote length (after whitespace folding): blocks ubiquitous words like "success" / "error"
MAX_ITEMS = 12                   # verify at most this many items (if the model piles up dozens, only the first are checked)
FILE_MAX = 64 << 20              # oversized files are not scanned (cannot verify = rejected)
MIN_SAW = 4                      # a screenshot needs at least this many chars of `saw` to count as fix evidence
SHOT_BEFORE = 3600               # earliest screenshot mtime before the event (notification push): a check-in / sweep pushes within minutes
                                 # (measured ~3.5 min); evidence dirs are shared by several jobs, so a wider window would admit other jobs' images
SHOT_AFTER = 1                   # must not be later than the event: evidence is captured before the push; a fixed filename overwritten by a later run
                                 # has a later mtime = rejected (1 s slack: notify_ctx ts is truncated to whole seconds)
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
_CHUNK = 4 << 20
_WS = re.compile(r"\s+")
_TRIM = "\"'“”‘’「」『』…. "


def norm(t: str) -> str:
    return _WS.sub(" ", t or "").strip()


PROOF_MARK = "已核证据"          # header of the "code-verified quotes" section at the end of an investigation conclusion (built by sysagent, recognised when truncated downstream)


def keep_proof(text: str, n: int) -> str:
    """Truncate the investigation conclusion to n chars **without losing the verified quotes** (appended at the end, a prefix cut would drop the whole section).
    Fits / no quote section → the plain prefix cut; does not fit → cut the diagnosis in front, the quote section stays at the end (still recognised when cut again on the way card → note).
    The quote section takes at most half by default, more if the first quote is longer; the diagnosis (what to change) keeps at least 1/4."""
    if len(text) <= n:
        return text
    head, mark, tail = text.partition("\n" + PROOF_MARK)
    if not mark:
        return text[:n]
    proof = PROOF_MARK + tail
    first = proof.find("」:") + 1 or len(proof.split(";", 1)[0])      # entry = path「quote」:note; the quote itself may contain 」
    proof = proof[:max(n - len(head) - 1, min(max(n // 2, first), n - n // 4))]
    return f"{head[:n - len(proof) - 1]}\n{proof}"


def _forms(quote: str) -> list[str]:
    """Accepted forms of a quote: as-is, JSON-escaped (non-ASCII kept / \\uXXXX)."""
    q = norm(quote).strip(_TRIM)
    out = [q]
    for ascii_ in (False, True):
        j = json.dumps(q, ensure_ascii=ascii_)[1:-1]
        if j not in out:
            out.append(j)
    return out


def file_has(path: Path, quote: str) -> bool:
    """The quote (any accepted form) appears verbatim in the file (after whitespace folding); read in overlapping chunks."""
    forms = _forms(quote)
    keep = max(len(f) for f in forms) * 2 + 64
    tail = ""
    dec = codecs.getincrementaldecoder("utf-8")(errors="ignore")     # multibyte chars split across chunk boundaries are not lost
    try:
        with open(path, "rb") as fh:
            while buf := fh.read(_CHUNK):
                flat = _WS.sub(" ", tail + dec.decode(buf))      # fold first, then keep the tail: long whitespace across a boundary cannot drop the first half (do not strip)
                if any(f in flat for f in forms):
                    return True
                tail = flat[-keep:]
    except OSError:
        return False
    return False


def file_sha256(path: Path) -> str:
    """sha256 (hex) of file content; unreadable / oversized -> "" (cannot verify = rejected)."""
    h = hashlib.sha256()
    try:
        if path.stat().st_size > FILE_MAX:
            return ""
        with open(path, "rb") as fh:
            while buf := fh.read(_CHUNK):
                h.update(buf)
    except OSError:
        return ""
    return h.hexdigest()


def _spans(v, at: int, out: list) -> int:
    """Compute [start, end) of every leaf value under `json.dumps(ensure_ascii=False, default=str)` default layout (", " / ": "); returns the end position."""
    if isinstance(v, dict):
        at += 1
        for i, (k, x) in enumerate(v.items()):
            at += (2 if i else 0) + len(json.dumps({k: 0}, ensure_ascii=False)) - 5 + 2   # '{"k": 0}' minus "{" and ": 0}" = the key; plus ": "
            at = _spans(x, at, out)
        return at + 1
    if isinstance(v, (list, tuple)):
        at += 1
        for i, x in enumerate(v):
            at = _spans(x, at + (2 if i else 0), out)
        return at + 1
    tok = json.dumps(v, ensure_ascii=False, default=str)
    out.append((at, at + len(tok), tok))
    return at + len(tok)


def seen_values(v, raw: str, at: int, cut: int) -> list[str]:
    """Result v serialized starts at raw[at] and the string is cut at `cut` -> leaf values the model can see (strings unquoted
    with JSON escapes kept, truncated ones keep the visible prefix; numbers / booleans as-is). Keys, brackets and empty
    containers are not values. Layout mismatch (serialization changed) -> [] (cannot verify = rejected)."""
    spans: list = []
    if at + _spans(v, 0, spans) > len(raw) or any(raw[s + at:e + at] != tok for s, e, tok in spans):
        return []
    out = []
    for s, e, tok in spans:
        s, e = s + at, e + at
        if s >= cut:
            break
        seg = raw[s:min(e, cut)]
        if tok.startswith('"'):
            seg = seg[1:-1] if e <= cut else seg[1:]
        if seg:
            out.append(seg)
    return out


def _under(p: Path, base: Path) -> bool:
    return p == base or base in p.parents


@dataclass
class Checker:
    """Verification context of one investigation: readable roots given to the agent, deny list, raw capability results actually given."""
    roots: tuple[str, ...]
    deny: tuple[str, ...] = ()
    #: successful capability results: (capability, the part actually placed in the prompt and visible to the model, after truncation)
    reads: list[tuple[str, str]] = field(default_factory=list)
    #: evidence paths registered by the notification (dirs or files, may use ~): only **file entries** can make a screenshot fix evidence
    anchors: tuple[str, ...] = ()
    #: event time (notification push ts, epoch seconds); missing = screenshots never count as fix evidence
    event_ts: float | None = None
    #: screenshot content hashes recorded at notification time {registered path: sha256 hex} (notify_ctx `evidence_sha`); missing = not fix evidence
    hashes: dict = field(default_factory=dict)

    def anchored(self, p: Path, saw: str) -> bool:
        """Whether this screenshot counts as file evidence for an auto-fix: non-empty saw + the registered screenshot itself + hash match + mtime near the event (no event time -> no)."""
        if len(saw.strip(_TRIM)) < MIN_SAW:
            return False
        own = [a for a in self.anchors if any(p == ra for _, ra in self._bases([str(Path(str(a)).expanduser())]))]
        if not own:                                   # file entries only; a dir + time window cannot be tied to a specific run
            return False
        want = {str(self.hashes.get(str(a)) or "").lower() for a in own} - {""}
        if not want or file_sha256(p) not in want:    # no recorded hash / content replaced (fixed filename overwritten by a later run) -> not this run's image
            return False
        if self.event_ts is None:
            return False
        try:
            mt, ts = p.stat().st_mtime, float(self.event_ts)
        except (OSError, TypeError, ValueError):
            return False
        return ts - SHOT_BEFORE <= mt <= ts + SHOT_AFTER

    def _bases(self, paths, follow: bool = True) -> list[tuple[Path, Path]]:
        """-> [(original path, resolved)]. follow=False (for deny): resolve only the parent, never follow the final link --
        a denied symlink blocks the link itself; the normal file it points to stays readable (seen in practice:
        a staging-dir link pointing back at a check-in log)."""
        out = []
        for r in paths:
            try:
                q = Path(r)
                out.append((q, q.resolve() if follow else q.parent.resolve() / q.name))
            except (OSError, ValueError, RuntimeError):     # NUL byte / symlink loop: skip this entry, do not crash the investigation
                continue
        return out

    def _locate(self, name: str) -> tuple[Path | None, str]:
        raw = Path(name).expanduser()
        roots, deny = self._bases(self.roots), self._bases(self.deny, follow=False)
        cands = [raw] if raw.is_absolute() else [r / raw for r, _ in roots]
        for c in cands:
            try:
                p = c.resolve()
            except (OSError, ValueError, RuntimeError):
                continue
            if not any(_under(p, rr) for _, rr in roots):
                continue
            if any(_under(c, d) or _under(p, d) or _under(p, rd) for d, rd in deny):
                return None, f"{raw.name} is outside the readable scope (blocked as secret / link)"
            if p.is_file():
                return p, ""
        return None, f"{raw.name} is not under the readable roots or does not exist"

    def one(self, e) -> tuple[str | None, str, bool]:
        """-> (verified display line, rejection reason, counts as file evidence (text quote; screenshots need `anchored`))."""
        if not isinstance(e, dict):
            return None, "no file + quote given (a bare sentence cannot be verified)", False
        saw = norm(str(e.get("saw") or ""))[:300]
        quote = norm(str(e.get("quote") or ""))[:400]
        qlen = len(quote.strip(_TRIM))
        if e.get("file"):
            p, why = self._locate(str(e.get("file"))[:500])
            if p is None:
                return None, why, False
            if p.suffix.lower() in IMAGE_EXT:     # display label is shown to the owner in replies (Chinese by design)
                return f"{p}(截图):{saw or '截图'}", "", self.anchored(p, saw)
            if qlen < MIN_QUOTE:
                return None, f"{p.name}: no verbatim quote given (at least {MIN_QUOTE} chars)", False
            try:
                big = p.stat().st_size > FILE_MAX
            except OSError:
                big = True
            if big or not file_has(p, quote):
                return None, f"{p.name}: quote not found in file", False
            return f"{p}「{quote.strip(_TRIM)}」:{saw}", "", True
        if e.get("read"):
            cap = norm(str(e.get("read")))[:60]
            if qlen < MIN_QUOTE:
                return None, f"{cap}: no quote from the result given", False
            forms = _forms(quote)
            if not any(c == cap and any(f in norm(t) for f in forms) for c, t in self.reads):
                return None, f"{cap}: quote not found in the capability result", False
            return f"{cap}「{quote.strip(_TRIM)}」:{saw}", "", False
        return None, "no file or read given (source cannot be cited)", False

    def check(self, items) -> tuple[list[str], int, list[str]]:
        """-> (verified display lines (file evidence first), number of file-evidence items (text quotes + anchored screenshots), rejection reasons)."""
        ok, later, bad, files = [], [], [], 0
        for e in (items if isinstance(items, list) else [])[:MAX_ITEMS]:
            try:
                shown, why, is_file = self.one(e)
            except (OSError, ValueError, RuntimeError) as x:      # odd path from the model: reject this item, never crash the whole investigation
                shown, why, is_file = None, f"citation could not be verified ({type(x).__name__})", False
            if shown:
                (ok if is_file else later).append(shown)
                files += is_file
            else:
                bad.append(why)
        return ok + later, files, bad
