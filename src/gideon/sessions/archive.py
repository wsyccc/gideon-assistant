# -*- coding: utf-8 -*-
"""Archive personal sessions to the NAS. Fully separate from dev-harness's work-session sync: it only manages
`transcripts/work/`, this module only manages `transcripts/personal/`.

## Ownership (by the session's working directory, cwd)
- `~/Personal/...` (any user's Personal) -> personal, archived;
- `~/Work/...`, `~/code/...` -> work, ⛔ untouched (dev-harness owns it);
- anything else (home dir, /tmp, scratchpad) -> unknown, listed only, never archived or searched;
- session ids explicitly named in `~/.config/gideon/session-overrides.toml` -> the named class (for personal
  discussions opened in a work directory).

## Destination (mirrors dev-harness so the same habits work)
`nas:~/transcripts/personal/<engine>/<machine>/<path relative to home>`, e.g.
`transcripts/personal/claude/mac/.claude_all/projects/-Users-alex-Personal-Gideon/<session>.jsonl`;
a session's companion directories (subagents / tool-results) are shipped with it.

## What counts as "archived"
SHA256 of every file on the NAS == SHA256 of the local file. Shipped but not verified = not archived; retried next round.
⛔ Neither local originals nor NAS copies are ever deleted (no reclamation in v1).
"""
from __future__ import annotations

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

PERSONAL, WORK, UNKNOWN = "personal", "work", "unknown"
NAS_ROOT = "transcripts/personal"
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "LogLevel=ERROR"]


@dataclass
class SessionFile:
    engine: str            # claude / codex
    profile: str           # .claude_all / .claude / .codex
    path: Path
    session_id: str
    cwd: str
    title: str = ""
    extra: list[Path] = field(default_factory=list)   # companion files (subagents / tool-results)
    hint: str = ""         # class already known from the project dir name (avoids reading each file)

    @property
    def files(self) -> list[Path]:
        return [self.path, *self.extra]


from ..hostid import host_id  # noqa: E402  -- single source of truth


def classify(cwd: str, home: Path, overrides: dict[str, str] | None = None, session_id: str = "",
             hint: str = "") -> str:
    if overrides and session_id in overrides:
        return overrides[session_id]
    if hint:
        return hint
    if not cwd:
        return UNKNOWN
    if re.match(r"^/(?:Users|home)/[^/]+/Personal(?:/|$)", cwd):     # any user's ~/Personal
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
    enc = str(home).replace("/", "-").replace(".", "-")
    return (f"{enc}-Work-", f"{enc}-code-")


def discover(home: Path) -> list[SessionFile]:
    out: list[SessionFile] = []
    work_prefixes = _work_dir_prefixes(home)
    for prof in sorted(home.glob(".claude*")):
        projects = prof / "projects"
        if not projects.is_dir():
            continue
        for f in projects.glob("*/*.jsonl"):
            if f.parent.name.startswith(work_prefixes):      # work dir: count only, never read files
                out.append(SessionFile("claude", prof.name, f, f.stem, "", hint=WORK))
                continue
            cwd, title = _claude_meta(f)
            side = f.with_suffix("")
            extra = sorted(p for p in side.rglob("*") if p.is_file()) if side.is_dir() else []
            out.append(SessionFile("claude", prof.name, f, f.stem, cwd, title, extra))
    codex = home / ".codex" / "sessions"
    if codex.is_dir():
        for f in codex.rglob("*.jsonl"):
            lines = _first_lines(f, 1)
            pl = (lines[0].get("payload") or {}) if lines else {}
            out.append(SessionFile("codex", ".codex", f, str(pl.get("id") or f.stem), str(pl.get("cwd") or "")))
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
        try:
            self.data = json.loads(path.read_text(encoding="utf-8"))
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


def _tar_bytes(base: Path, files: list[Path]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for f in files:
            ti = tf.gettarinfo(str(f), arcname=str(f.relative_to(base)))
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = ""
            with f.open("rb") as fh:
                tf.addfile(ti, fh)
    return buf.getvalue()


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

    def as_dict(self) -> dict:
        return {"archived": self.archived, "skipped_up_to_date": self.skipped, "failed": self.failed,
                "unknown_not_archived": len(self.unknown), "unknown_sample": self.unknown[:5],
                "work_ignored": self.work, "expired_not_uploaded": self.expired}


def sync(home: Path, index: Index, run: Callable[[str, bytes], tuple[int, str, str]], *,
         host: str | None = None, nas_root: str = NAS_ROOT, overrides: dict[str, str] | None = None,
         dry_run: bool = False) -> SyncReport:
    host = host or host_id()
    rep = SyncReport()
    for s in discover(home):
        cls = classify(s.cwd, home, overrides, s.session_id, s.hint)
        if cls == WORK:
            rep.work += 1
            continue
        if s.hint and cls == PERSONAL and not s.extra:          # work-dir session overridden as personal: add its companion files
            side = s.path.with_suffix("")
            s.extra = sorted(p for p in side.rglob("*") if p.is_file()) if side.is_dir() else []
        if cls == UNKNOWN:
            rep.unknown.append(f"{s.engine}:{s.session_id} cwd={s.cwd or '?'}")
            continue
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
        dest_dir = f"{nas_root}/{s.engine}/{host}"
        rels = [str(f.relative_to(home)) for f in todo]
        stats = {r: (home / r).stat() for r in rels}          # stat before hashing: the watermark must record the version that was hashed
        local = {r: sha256(home / r) for r in rels}
        try:
            rc, out, err = run(remote_cmd(dest_dir, rels), _tar_bytes(home, todo))
        except Exception as e:  # noqa: BLE001 -- one session timing out must not void the whole round (and its verified watermarks)
            rep.failed[s.session_id] = f"{type(e).__name__}: {e}"[:200]
            continue
        if rc != 0:
            rep.failed[s.session_id] = f"rc={rc} {err.strip()[:200]}"
            continue
        remote = {}
        for line in out.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2:
                remote[parts[1].lstrip("*")] = parts[0]
        bad = [r for r in rels if remote.get(r) != local[r]]
        if bad:
            rep.failed[s.session_id] = f"checksum mismatch: {bad[:3]}"
            continue
        for r in rels:
            index.mark(home / r, local[r], f"{dest_dir}/{r}", st=stats[r])
        rep.archived.append(f"{s.engine}:{s.session_id} {len(rels)} files -> {dest_dir}")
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
    for s in discover(home):
        snippet = ""
        meta_ok = not s.hint or q in s.session_id.lower() or q in s.path.parent.name.lower()
        if s.hint and meta_ok and s.engine == "claude":
            s.cwd, s.title = _claude_meta(s.path)
        hit = meta_ok and q in f"{s.session_id} {s.cwd} {s.title}".lower()
        if not hit:
            if not body or classify(s.cwd, home, overrides, s.session_id, s.hint) != PERSONAL:
                continue
            snippet = body_snippet(s.path, q)
            if not snippet:
                continue
        cls = classify(s.cwd, home, overrides, s.session_id, s.hint)
        e = index.data.get(str(s.path)) or {}
        resume = (f"cd {shlex.quote(s.cwd)} && claude --resume {s.session_id}" if s.engine == "claude"
                  else f"codex resume {s.session_id}")
        out.append({"engine": s.engine, "session_id": s.session_id, "class": cls, "cwd": s.cwd, "title": s.title,
                    "local": str(s.path), "nas": ("nas:~/" + e["dest"]) if e.get("dest") else None,
                    "archived_at": e.get("verified_at"), "resume": resume, "match": snippet or None,
                    "modified": time.strftime("%Y-%m-%d %H:%M", time.localtime(s.path.stat().st_mtime))})
    out.sort(key=lambda x: x["modified"], reverse=True)
    return out[:limit]
