# -*- coding: utf-8 -*-
"""Archive personal sessions to the NAS. Fully separate from dev-harness's work-session sync: it only manages
`transcripts/work/`, this module only manages `transcripts/personal/`.

## Ownership (by the session's working directory, cwd)
- `~/Personal/...` (any user's Personal) and personal project dirs (external repos, dispatch worktrees, `~/Work/android`, see `scope.py`) -> personal, archived;
- other `~/Work/...`, `~/code/...` -> work (company), ⛔ untouched (dev-harness owns it);
- anything else (home dir, /tmp, scratchpad) -> unknown, listed only, never archived or searched;
- session ids explicitly named in `~/.config/gideon/session-overrides.toml` -> the named class (for personal
  discussions opened in a work directory).

## What is scanned
`~/.claude*`, `~/.codex*`, plus Gideon's own session dirs (dispatch / runner / ask `claude-home/`, `dispatch/codex-home/`).

## Destination (mirrors dev-harness so the same habits work)
`nas:~/transcripts/personal/<engine>/<machine>/<path relative to home>`, e.g.
`transcripts/personal/claude/mac/.claude_all/projects/-Users-alex-Personal-Gideon/<session>.jsonl`;
a session's companion directories (subagents / tool-results) are shipped with it.

## What counts as "archived"
SHA256 of every file on the NAS == SHA256 of the local file. Shipped but not verified = not archived; retried next round.
Before shipping, the same relative path under NAS `transcripts/work|personal` is checked: content already there (identical, or local is
a prefix of it) is not re-sent; a larger file in personal is never overwritten by a smaller one (diverged content is saved as
`.gideon-alt`). One round at a time per machine (file lock). Comparison is per file, so one session's files may be split between work /
personal (the NAS 2-year retention works per tree; the main jsonl is always appended last and never expires before its attachments).
⛔ Neither local originals nor NAS copies are ever deleted (no reclamation in v1).
"""
from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
import re
import shlex
import socket
import subprocess
import tarfile
import time
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from ..dev.nasprune import expired
from .scope import Roots, encode, personal_roots

PERSONAL, WORK, UNKNOWN = "personal", "work", "unknown"
NAS_ROOT = "transcripts/personal"
NAS_WORK_ROOT = "transcripts/work"          # dev-harness's destination: read for comparison only, never written
STATE_REL = ".local/state/gideon"           # Gideon's own session dirs live under this (home-relative, same layout on the NAS)
ALT = ".gideon-alt"                         # suffix for diverged copies (no common suffix: it would collide with real attachments)
BATCH_FILES, BATCH_BYTES = 100, 64 * 1024 * 1024      # cap per ssh call: file names go on the command line, sessions with many attachments are batched
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "LogLevel=ERROR"]


@dataclass
class SessionFile:
    engine: str            # claude / codex
    profile: str           # .claude_all / .claude / .codex; for Gideon's own session dirs = home-relative path
    path: Path
    session_id: str
    cwd: str
    title: str = ""
    extra: list[Path] = field(default_factory=list)   # companion files (subagents / tool-results)
    hint: str = ""         # class already known from the project dir name (avoids reading each file)
    private: bool = False  # in Gideon's own session dirs (started by dispatch / ask / runner; user messages are machine-written)

    @property
    def files(self) -> list[Path]:
        return [self.path, *self.extra]


from ..hostid import host_id  # noqa: E402  -- single source of truth


def classify(cwd: str, home: Path, overrides: dict[str, str] | None = None, session_id: str = "",
             hint: str = "", roots: Roots | None = None) -> str:
    if overrides and session_id in overrides:
        return overrides[session_id]
    if hint:
        return hint
    if not cwd:
        return UNKNOWN
    if re.match(r"^/(?:Users|home)/[^/]+/Personal(?:/|$)", cwd):     # any user's ~/Personal
        return PERSONAL
    if (roots if roots is not None else personal_roots(home)).matches(cwd):   # overrides "under Work = company" below
        return PERSONAL
    try:
        rel = Path(cwd).resolve().relative_to(home.resolve())
    except ValueError:
        return UNKNOWN
    top = rel.parts[0] if rel.parts else ""
    if top == "Personal":
        return PERSONAL
    if top in ("Work", "code"):
        return WORK
    return UNKNOWN


def load_overrides(path: Path | None = None) -> dict[str, str]:
    p = path or Path(os.path.expanduser("~/.config/gideon/session-overrides.toml"))
    if not p.exists():
        return {}
    d = tomllib.loads(p.read_text(encoding="utf-8"))
    out = {}
    for item in d.get("session", []):
        if item.get("class") in (PERSONAL, WORK, UNKNOWN) and item.get("id"):
            out[str(item["id"])] = item["class"]
    return out


def _first_lines(p: Path, n: int = 60) -> list[dict]:
    out = []
    try:
        with p.open(encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i >= n:
                    break
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(d, dict):
                    out.append(d)
    except OSError:
        pass
    return out


def _claude_meta(p: Path) -> tuple[str, str]:
    cwd, title = "", ""
    for d in _first_lines(p):
        cwd = cwd or str(d.get("cwd") or "")
        if not title and d.get("type") == "user" and not d.get("isMeta"):
            c = (d.get("message") or {}).get("content")
            if isinstance(c, str):
                title = c
            elif isinstance(c, list):
                title = " ".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text")
        if d.get("type") == "summary" and d.get("summary"):
            title = d["summary"]
        if cwd and title:
            break
    return cwd, title.strip().replace("\n", " ")[:120]


def _work_dir_prefixes(home: Path) -> tuple[str, ...]:
    enc = encode(str(home))
    return (f"{enc}-Work-", f"{enc}-code-")


def _claude_dirs(home: Path):
    """(config dir, is it Gideon's own). One physical projects/ (shared via symlink) is yielded once, the first by name wins (same as dev-harness)."""
    own = home / STATE_REL / "agents" / "claude-home"
    seen = set()
    for dirs, private in ((home.glob(".claude*"), False), (own.glob("*"), True), (own.glob("ask/*"), True)):
        for d in sorted(dirs):
            projects = d / "projects"
            if not projects.is_dir():
                continue
            real = projects.resolve()
            if real not in seen:
                seen.add(real)
                yield d, private


def _codex_dirs(home: Path):
    """(session root, config dir, is it Gideon's own)."""
    own = home / STATE_REL / "dispatch" / "codex-home"
    seen = set()
    for dirs, private in ((home.glob(".codex*"), False), (own.glob("*"), True)):
        for d in sorted(dirs):
            for sub in ("sessions", "archived_sessions"):
                base = d / sub
                if base.is_dir() and base.resolve() not in seen:
                    seen.add(base.resolve())
                    yield base, d, private


def _sidecar(f: Path) -> list[Path]:
    side = f.with_suffix("")
    if side.is_symlink() or not side.is_dir():
        return []
    return sorted(p for p in side.rglob("*") if p.is_file() and not p.is_symlink()     # symlinks may point outside the session
                  and not set("\t\r\n") & set(str(p.relative_to(side))))              # the compare protocol is line / tab separated


def discover(home: Path, roots: Roots | None = None) -> list[SessionFile]:
    roots = roots if roots is not None else personal_roots(home)
    out: list[SessionFile] = []
    work_prefixes = _work_dir_prefixes(home)
    for prof, private in _claude_dirs(home):
        name = str(prof.relative_to(home)) if private else prof.name
        for f in (prof / "projects").glob("*/*.jsonl"):
            if f.is_symlink():                                    # unknown symlink target: don't follow and upload
                continue
            in_work = f.parent.name.startswith(work_prefixes)
            cwd, title = "", ""
            if not in_work or roots.maybe_key(f.parent.name):     # in work dirs only read those that may be personal projects
                cwd, title = _claude_meta(f)
            if in_work and not cwd:                               # the rest are only counted
                out.append(SessionFile("claude", name, f, f.stem, "", hint=WORK, private=private))
                continue
            out.append(SessionFile("claude", name, f, f.stem, cwd, title, _sidecar(f), private=private))
    for base, prof, private in _codex_dirs(home):
        name = str(prof.relative_to(home)) if private else prof.name
        for f in base.rglob("rollout-*.jsonl"):
            if f.is_symlink():
                continue
            lines = _first_lines(f, 1)
            pl = (lines[0].get("payload") or {}) if lines else {}
            out.append(SessionFile("codex", name, f, str(pl.get("id") or f.stem), str(pl.get("cwd") or ""),
                                   private=private))
    return out


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class Index:
    """Local archive watermark: path -> {size, mtime_ns, sha256, dest, verified_at}."""

    def __init__(self, path: Path):
        self.path = path
        self.load()

    def load(self) -> None:
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self.data = {}

    def up_to_date(self, p: Path) -> bool:
        e = self.data.get(str(p))
        if not e:
            return False
        st = p.stat()
        return e.get("size") == st.st_size and e.get("mtime_ns") == st.st_mtime_ns and bool(e.get("verified_at"))

    def mark(self, p: Path, digest: str, dest: str, st: os.stat_result | None = None) -> None:
        st = st or p.stat()
        self.data[str(p)] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": digest, "dest": dest,
                             "verified_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=0), encoding="utf-8")
        os.replace(tmp, self.path)


def remote_cmd(dest_dir: str, rels: list[str]) -> str:
    """Remote side: untar into the target dir, then sha256 every file (the NAS has sha256sum; local tests fall back to shasum)."""
    import shlex
    q = " ".join(shlex.quote(r) for r in rels)
    d = shlex.quote(dest_dir)
    return (f"set -e; mkdir -p {d}; tar -xf - -C {d}; cd {d}; "
            f"if command -v sha256sum >/dev/null 2>&1; then sha256sum -- {q}; else shasum -a 256 -- {q}; fi")


def probe_cmd(work_dir: str, personal_dir: str) -> str:
    """Remote, read only: stdin lines "local byte count<TAB>relative path"; for files present in either destination reply
    "w|p<TAB>size<TAB>sha256 of the first n bytes<TAB>path" (shorter than local on the NAS → not hashed, `-`)."""
    w, p = shlex.quote(work_dir), shlex.quote(personal_dir)
    return ("set -e; if command -v sha256sum >/dev/null 2>&1; then h() { sha256sum; }; "
            "else h() { shasum -a 256; }; fi; "
            "T=$(printf '\\t'); while IFS=\"$T\" read -r n r; do for side in w p; do "
            f"if [ $side = w ]; then f={w}/\"$r\"; else f={p}/\"$r\"; fi; "
            "[ -f \"$f\" ] || continue; s=$(($(wc -c < \"$f\"))); d=-; "
            "if [ \"$s\" -ge \"$n\" ]; then "
            "if [ \"$n\" -eq 0 ]; then d=$(h </dev/null); else d=$(head -c \"$n\" \"$f\" | h); fi; d=${d%% *}; fi; "
            "printf '%s\\t%s\\t%s\\t%s\\n' \"$side\" \"$s\" \"$d\" \"$r\"; done; done")


def _tar_bytes(items: list[tuple[str, bytes, os.stat_result]]) -> bytes:
    """(archive name, content, source stat) → tar. The caller reads content once, so hash and upload are the same bytes (consistent even while being written)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for name, data, st in items:
            ti = tarfile.TarInfo(name)
            ti.size, ti.mtime, ti.mode = len(data), st.st_mtime, st.st_mode & 0o777
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def _batches(files: list[Path]):
    batch: list[Path] = []
    size = 0
    for f in files:
        try:
            n = f.stat().st_size
        except FileNotFoundError:           # just removed (session expiry cleanup / codex-home expiry)
            continue
        if batch and (len(batch) >= BATCH_FILES or size + n > BATCH_BYTES):
            yield batch
            batch, size = [], 0
        batch.append(f)
        size += n
    if batch:
        yield batch


def ssh_runner(target: str = "nas") -> Callable[[str, bytes], tuple[int, str, str]]:
    def run(cmd: str, data: bytes) -> tuple[int, str, str]:
        p = subprocess.run(["ssh", *SSH_OPTS, target, cmd], input=data, capture_output=True, timeout=600)
        return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
    return run


@dataclass
class SyncReport:
    archived: list[str] = field(default_factory=list)
    skipped: int = 0
    failed: dict[str, str] = field(default_factory=dict)
    unknown: list[str] = field(default_factory=list)
    work: int = 0
    expired: int = 0       # whole session past the NAS retention window: skip (NAS pruning would delete it and it would be re-uploaded as missing)
    already: int = 0       # files: same content already in NAS work / personal, not re-sent
    kept_larger: int = 0   # files: NAS copy is larger (local is its prefix), not overwritten
    diverged: list[str] = field(default_factory=list)   # larger but different in personal: where the local copy was saved aside
    busy: bool = False     # another round is running, nothing done this time

    def as_dict(self) -> dict:
        return {"archived": self.archived, "skipped_up_to_date": self.skipped, "failed": self.failed,
                "unknown_not_archived": len(self.unknown), "unknown_sample": self.unknown[:5],
                "work_ignored": self.work, "expired_not_uploaded": self.expired, "already_on_nas": self.already,
                "kept_larger_on_nas": self.kept_larger, "diverged_saved_aside": self.diverged,
                "skipped_another_run": self.busy}


def _call(run, cmd: str, data: bytes) -> str:
    rc, out, err = run(cmd, data)
    if rc != 0:
        raise RuntimeError(f"rc={rc} {err.strip()[:200]}")
    return out


def _push_batch(home: Path, files: list[Path], index: Index, run, dest_dir: str, work_dir: str,
                rep: SyncReport) -> int:
    """One batch: compare with the NAS → send only what's missing → record the watermark only after SHA256 readback matches. Returns files uploaded; raises on failure."""
    items = {}
    for f in files:
        try:
            st = f.stat()                               # stat before reading: if appended afterwards, next round's mtime differs and it is re-sent
            data = f.read_bytes()
        except FileNotFoundError:
            continue
        items[str(f.relative_to(home))] = (f, data, hashlib.sha256(data).hexdigest(), st)
    if not items:
        return 0
    names = {rel: (rel, rel + ALT, f"{rel}{ALT}-{v[2][:8]}") for rel, v in items.items()}     # original name, diverged copies
    asked = "".join(f"{len(items[rel][1])}\t{name}\n" for rel in items for name in names[rel])
    seen = {}                                           # (w|p, path) → (size, hash of first n bytes)
    for line in _call(run, probe_cmd(work_dir, dest_dir), asked.encode()).splitlines():
        parts = line.split("\t", 3)
        if len(parts) == 4:
            seen[parts[0], parts[3]] = (int(parts[1]), parts[2])
    upload: dict[str, str] = {}                         # archive name → local relative path
    for rel, (f, data, digest, st) in items.items():
        n = len(data)
        have = next(((side, name) for name in names[rel] for side in ("w", "p")
                     if seen.get((side, name), (-1, ""))[0] >= n and seen[side, name][1] == digest), None)
        if have:
            side, name = have
            index.mark(f, digest, f"{work_dir if side == 'w' else dest_dir}/{name}", st=st)
            if seen[have][0] == n:
                rep.already += 1
            else:
                rep.kept_larger += 1
            continue
        # never overwrite a larger one in personal: save the local (diverged) copy aside
        free = next((c for c in names[rel] if seen.get(("p", c), (-1, ""))[0] <= n
                     and (c == rel or c not in items)), None)       # skip alternate names that collide with a real attachment in this batch
        if free is None:
            raise RuntimeError(f"no writable name (all larger than local), not overwriting: {rel}")
        upload[free] = rel
    if not upload:
        return 0
    tar = _tar_bytes([(name, items[rel][1], items[rel][3]) for name, rel in upload.items()])
    remote = {}
    for line in _call(run, remote_cmd(dest_dir, list(upload)), tar).splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2:
            remote[parts[1].lstrip("*")] = parts[0]
    bad = [name for name, rel in upload.items() if remote.get(name) != items[rel][2]]
    if bad:
        raise RuntimeError(f"checksum mismatch: {bad[:3]}")
    for name, rel in upload.items():
        f, _, digest, st = items[rel]
        index.mark(f, digest, f"{dest_dir}/{name}", st=st)
        if name != rel:
            rep.diverged.append(f"{dest_dir}/{name}")
    return len(upload)


def sync(home: Path, index: Index, run: Callable[[str, bytes], tuple[int, str, str]], *,
         host: str | None = None, nas_root: str = NAS_ROOT, work_root: str = NAS_WORK_ROOT,
         overrides: dict[str, str] | None = None, dry_run: bool = False, roots: Roots | None = None) -> SyncReport:
    """One archive round. If manual and scheduled runs collide the later one returns at once (busy): compare and write are two ssh calls, concurrency would overwrite new copies using a stale snapshot."""
    index.path.parent.mkdir(parents=True, exist_ok=True)
    with index.path.with_suffix(".lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return SyncReport(busy=True)
        index.load()                                              # read after locking: don't overwrite the previous round's watermarks with stale ones
        return _sync(home, index, run, host=host, nas_root=nas_root, work_root=work_root, overrides=overrides,
                     dry_run=dry_run, roots=roots)


def _sync(home: Path, index: Index, run, *, host: str | None, nas_root: str, work_root: str,
          overrides: dict[str, str] | None, dry_run: bool, roots: Roots | None) -> SyncReport:
    host = host or host_id()
    roots = roots if roots is not None else personal_roots(home)
    rep = SyncReport()
    for s in discover(home, roots):
        cls = classify(s.cwd, home, overrides, s.session_id, s.hint, roots)
        if cls == WORK:
            rep.work += 1
            continue
        if s.hint and cls == PERSONAL and not s.extra:          # work-dir session overridden as personal: add its companion files
            s.extra = _sidecar(s.path)
        if cls == UNKNOWN:
            rep.unknown.append(f"{s.engine}:{s.session_id} cwd={s.cwd or '?'}")
            continue
        try:
            todo = [f for f in s.files if f.exists() and not index.up_to_date(f)]
            if todo and all(f.exists() and expired(f.stat().st_mtime) for f in s.files):
                rep.expired += 1                                  # no re-upload: newest mtime of the whole tree is past retention
                continue
            if not todo:
                rep.skipped += 1
                continue
            if dry_run:
                rep.archived.append(f"(dry-run) {s.engine}:{s.session_id} {len(todo)} files")
                continue
            dest_dir, work_dir = f"{nas_root}/{s.engine}/{host}", f"{work_root}/{s.engine}/{host}"
            sent = 0
            for batch in _batches(todo):
                sent += _push_batch(home, batch, index, run, dest_dir, work_dir, rep)
                index.save()                                      # the first round is long: an interruption must not lose watermarks
        except Exception as e:  # noqa: BLE001 -- one session timing out must not void the whole round (and its verified watermarks)
            rep.failed[s.session_id] = f"{type(e).__name__}: {e}"[:200]
            continue
        if sent:
            rep.archived.append(f"{s.engine}:{s.session_id} {sent} files -> {dest_dir}")
    if not dry_run:
        index.save()
    return rep


def body_snippet(p: Path, q: str, width: int = 60) -> str:
    """First snippet in the session body (Claude user/assistant text, codex messages) containing q; "" if none. q is lowercased."""
    try:
        with p.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if q not in line.lower():           # cheap prefilter: skip parsing lines that do not contain q at all
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(d, dict) or d.get("type") not in ("user", "assistant", "response_item"):
                    continue
                m = d.get("message") if isinstance(d.get("message"), dict) else d.get("payload")
                c = m.get("content") if isinstance(m, dict) else None
                if isinstance(c, list):
                    c = " ".join(x.get("text", "") for x in c if isinstance(x, dict) and isinstance(x.get("text"), str))
                if not isinstance(c, str):
                    continue
                i = c.lower().find(q)
                if i >= 0:
                    return c[max(0, i - width): i + len(q) + width].replace("\n", " ")
    except OSError:
        pass
    return ""


def find(home: Path, index: Index, query: str, *, overrides: dict[str, str] | None = None, limit: int = 20,
         body: bool = True) -> list[dict]:
    """Find by id / dir / title; with body=True also by body keyword (personal sessions only; ⛔ never reads work / unknown bodies)."""
    q = query.lower()
    out = []
    roots = personal_roots(home)
    for s in discover(home, roots):
        snippet = ""
        meta_ok = not s.hint or q in s.session_id.lower() or q in s.path.parent.name.lower()
        if s.hint and meta_ok and s.engine == "claude":
            s.cwd, s.title = _claude_meta(s.path)
        hit = meta_ok and q in f"{s.session_id} {s.cwd} {s.title}".lower()
        if not hit:
            if not body or classify(s.cwd, home, overrides, s.session_id, s.hint, roots) != PERSONAL:
                continue
            snippet = body_snippet(s.path, q)
            if not snippet:
                continue
        cls = classify(s.cwd, home, overrides, s.session_id, s.hint, roots)
        e = index.data.get(str(s.path)) or {}
        var = "CLAUDE_CONFIG_DIR" if s.engine == "claude" else "CODEX_HOME"
        elsewhere = s.private or (s.engine == "codex" and s.profile != ".codex")     # outside the default dir must be pointed to
        env = f"{var}={shlex.quote(str(home / s.profile))} " if elsewhere else ""
        resume = (f"cd {shlex.quote(s.cwd)} && {env}claude --resume {s.session_id}" if s.engine == "claude"
                  else f"{env}codex resume {s.session_id}")
        if s.private and s.engine == "codex":
            resume += "  # dispatch sessions delete login credentials at wrap-up; provide credentials before resuming"
        out.append({"engine": s.engine, "session_id": s.session_id, "class": cls, "cwd": s.cwd, "title": s.title,
                    "local": str(s.path), "nas": ("nas:~/" + e["dest"]) if e.get("dest") else None,
                    "archived_at": e.get("verified_at"), "resume": resume, "match": snippet or None,
                    "modified": time.strftime("%Y-%m-%d %H:%M", time.localtime(s.path.stat().st_mtime))})
    out.sort(key=lambda x: x["modified"], reverse=True)
    return out[:limit]
