# -*- coding: utf-8 -*-
"""Scheduled cleanup of records on the Synology. Design doc: `docs/design/nasprune.md`.

Retention 2 years: a unit (the **newest** mtime in its whole tree, not the dir's own mtime) is deleted only when ≥ RETENTION_DAYS old.
Scope is decided solely by the SCOPES registry in this file; directories in FORBIDDEN (memory / pg / models / hubs …) are never touched.
rsync only for listing (`--list-only -r`) and deleting (empty dir + filter rules `--delete`), ⛔ never `ssh nas '<sh>'`; everything is relisted after deletion to verify.
Dry run by default; real deletion needs `--execute` and `armed = true` in `config/nasprune.toml` (set only after the owner has reviewed a dry-run list).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .. import config as C

NAS_TARGET = "nas"
RETENTION_DAYS = 730            # 2 years: single source of truth; the "no re-upload" checks in archive.py / logship.py reference it too
MIN_RETENTION_DAYS = 365        # floor: the command line may not go below it (guards against wiping by mistake)
DAY = 86400
RSYNC_SSH = "ssh -o BatchMode=yes -o ConnectTimeout=10 -o LogLevel=ERROR"
#: Synology top-level dirs that are never cleaned (knowledge / databases / models belong to others or are irreplaceable; hubs are cleaned by dev-harness after 1 year)
FORBIDDEN = ("memory", "pg", "models", "hubs", "pod-salvage", "tmp", ".ssh")
BATCH = 200                     # max units deleted per rsync call

Runner = Callable[[list[str]], tuple[int, str, str]]


def expired(mtime: float, now: float | None = None, days: int = RETENTION_DAYS) -> bool:
    """Is the local file's mtime past retention? (sessions sync / logship no longer upload such files, so they aren't re-uploaded as "missing" after cleanup)"""
    return (time.time() if now is None else now) - mtime >= days * DAY


def check_days(days: int) -> int:
    if days < MIN_RETENTION_DAYS:
        raise ValueError(f"retention {days} days is below the {MIN_RETENTION_DAYS}-day floor; refused (guards against wiping by mistake)")
    return days


# ---------------------------------------------------------------- Registry

def _parts_unit(depth: int) -> Callable[[tuple[str, ...]], list[tuple[str, ...]]]:
    """Unit = the first depth levels relative to the scope root; files with fewer than depth levels are their own unit."""
    return lambda parts: [parts[:depth]]


def _session_unit(parts: tuple[str, ...]) -> list[tuple[str, ...]]:
    """transcripts: a Claude session = projects/<project>/<session>.jsonl + the same-named sidecar dir (one unit); a Codex session = each file under sessions/."""
    if "projects" in parts:
        i = parts.index("projects")
        if len(parts) > i + 2:
            head = parts[:i + 3]
            if head[-1].endswith(".jsonl"):
                return [head, head[:-1] + (head[-1][:-6],)]
            return [head[:-1] + (head[-1] + ".jsonl",), head]      # the main name is always .jsonl; the sidecar dir joins the same unit
    return [parts]


@dataclass(frozen=True)
class Scope:
    id: str
    root: str                                   # relative to the ai_agent home on the Synology
    unit: Callable[[tuple[str, ...]], list[tuple[str, ...]]]
    why: str
    skip_top: tuple[str, ...] = ()              # first-level names under the scope root that don't belong to this scope


SCOPES: tuple[Scope, ...] = (
    Scope("logs", "logs/gideon", _parts_unit(3), "service logs (monthly) and records shipped by logship: <host>/<program id>/<file>"),
    Scope("findings-backup", "findings/backup", _parts_unit(1), "nightly findings backups, one dir per day"),
    Scope("findings-legacy", "findings", _parts_unit(1), "legacy findings final drafts etc. (backup/ has its own scope)", skip_top=("backup",)),
    Scope("transcripts", "transcripts", _session_unit, "Claude / Codex sessions from each host (personal / work / unsorted)"),
    Scope("artifacts", "artifacts", _parts_unit(2), "outputs under design / personal / plans / work, one unit per <kind>/<name>"),
)


def check_scopes(scopes: tuple[Scope, ...] = SCOPES) -> None:
    for s in scopes:
        top = s.root.split("/", 1)[0]
        if top in FORBIDDEN or ".." in s.root.split("/"):
            raise ValueError(f"scope {s.id} lies inside a never-cleaned dir: {s.root}")


# ---------------------------------------------------------------- Listing

_LINE = re.compile(r"^(\S{10})\s+([\d,]+)\s+(\d{4})/(\d\d)/(\d\d)\s+(\d\d):(\d\d):(\d\d)\s(.*)$")


def parse_list(out: str) -> list[tuple[str, bool, float]]:
    """`rsync -r --list-only` output → [(relative path, is dir, mtime seconds (Synology local time treated as UTC; fine for day-level criteria))]."""
    import calendar
    rows = []
    for ln in out.splitlines():
        m = _LINE.match(ln)
        if not m:
            continue
        name = m.group(9)
        if " -> " in name and m.group(1).startswith("l"):
            name = name.split(" -> ", 1)[0]
        if name == ".":
            continue
        t = calendar.timegm((int(m.group(3)), int(m.group(4)), int(m.group(5)),
                             int(m.group(6)), int(m.group(7)), int(m.group(8))))
        rows.append((name, m.group(1).startswith("d"), float(t)))
    return rows


@dataclass
class Unit:
    scope: str
    key: str                                     # main path relative to the NAS home
    members: list[str]                           # top-level members to delete (relative to the NAS home)
    newest: float
    files: int

    def age_days(self, now: float) -> float:
        return (now - self.newest) / DAY


def build_units(scope: Scope, rows: list[tuple[str, bool, float]], base: str = "") -> list[Unit]:
    """Group a scope's listing into units; unit mtime = newest mtime of files in its whole tree (empty dirs use their own)."""
    prefix = (base + "/" if base else "") + scope.root + "/"
    dirs_with_files = {n.rsplit("/", 1)[0] for n, isd, _ in rows if "/" in n}
    units: dict[tuple[str, ...], Unit] = {}
    for name, isdir, mt in rows:
        parts = tuple(name.split("/"))
        if parts[0] in scope.skip_top:
            continue
        if isdir and name in dirs_with_files:      # non-empty dirs don't count toward mtime (dir mtime is rewritten by deletes / syncs)
            continue
        us = scope.unit(parts)
        main = us[0]
        u = units.get(main)
        if u is None:
            u = units[main] = Unit(scope.id, prefix + "/".join(main), [], 0.0, 0)
        for m in us:
            p = prefix + "/".join(m)
            if p not in u.members:
                u.members.append(p)
        u.newest = max(u.newest, mt)
        u.files += 1
    return list(units.values())


# ---------------------------------------------------------------- rsync

def rsync_runner() -> Runner:
    def run(args: list[str]) -> tuple[int, str, str]:
        p = subprocess.run(["rsync", "-e", RSYNC_SSH, *args], capture_output=True, text=True, timeout=3600)
        return p.returncode, p.stdout, p.stderr
    return run


def list_scope(scope: Scope, run: Runner, base: str = "") -> list[tuple[str, bool, float]]:
    src = f"{NAS_TARGET}:{(base + '/' if base else '')}{scope.root}/"
    rc, out, err = run(["-r", "--list-only", src])
    if rc != 0 and "No such file or directory" in err:
        return []                                  # scope root doesn't exist yet = nothing to clean
    if rc != 0:
        raise RuntimeError(f"listing {scope.root} failed rc={rc}: {err.strip()[:200]}")
    return parse_list(out)


def _esc(p: str) -> str:
    return re.sub(r"([\\*?\[])", r"\\\1", p)


def filter_rules(members: list[str], scope_root: str, base: str = "") -> tuple[list[str], list[str]]:
    """Members → rsync filter rules (allow only these members and their whole subtrees, protect everything else) and ancestor dirs to mirror on the sender."""
    root = (base + "/" if base else "") + scope_root + "/"
    rules, anc = [], set()
    for m in members:
        if not m.startswith(root):
            raise ValueError(f"member outside scope: {m}")
        rel = m[len(root):]
        parts = rel.split("/")
        for i in range(1, len(parts)):
            anc.add("/".join(parts[:i]))
        rules += [f"+ /{_esc(rel)}", f"+ /{_esc(rel)}/***"]
    rules += [f"+ /{_esc(a)}/" for a in sorted(anc)]
    return rules + ["- *"], sorted(anc)


def delete_members(scope: Scope, members: list[str], run: Runner, base: str = "") -> None:
    check_scopes((scope,))
    rules, anc = filter_rules(members, scope.root, base)
    with tempfile.TemporaryDirectory(prefix="nasprune-") as td:
        empty = Path(td) / "empty"
        empty.mkdir()
        for a in anc:                              # mirror ancestor dirs on the sender so rsync doesn't treat them as "to delete"
            (empty / a).mkdir(parents=True, exist_ok=True)
        ff = Path(td) / "rules"
        ff.write_text("\n".join(rules) + "\n", encoding="utf-8")
        dst = f"{NAS_TARGET}:{(base + '/' if base else '')}{scope.root}/"
        rc, _, err = run(["-r", "--delete", f"--filter=. {ff}", f"{empty}/", dst])
        if rc != 0:
            raise RuntimeError(f"rsync delete failed rc={rc}: {err.strip()[:300]}")


# ---------------------------------------------------------------- One round

@dataclass
class Report:
    mode: str                                    # dry-run / executed
    now: float
    days: int
    scopes: dict = field(default_factory=dict)   # id → {total, expired, deleted, bytes?}
    candidates: list = field(default_factory=list)
    deleted: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    note: str = ""

    def as_dict(self) -> dict:
        d = self.__dict__.copy()
        d["candidates"] = len(self.candidates)
        d["deleted"] = len(self.deleted)
        d["sample"] = self.candidates[:10]
        return d


def armed(root: Path | None = None) -> bool:
    p = (root or C.REPO_ROOT) / "config" / "nasprune.toml"
    try:
        return bool(tomllib.loads(p.read_text(encoding="utf-8")).get("armed", False))
    except (OSError, ValueError):
        return False


def run_once(*, run: Runner | None = None, now: float | None = None, days: int = RETENTION_DAYS,
             execute: bool = False, is_armed: bool | None = None, base: str = "",
             scopes: tuple[Scope, ...] = SCOPES) -> Report:
    check_days(days)
    check_scopes(scopes)
    now = time.time() if now is None else now
    run = run or rsync_runner()
    is_armed = armed() if is_armed is None else is_armed
    real = execute and is_armed
    rep = Report("executed" if real else "dry-run", now, days)
    if execute and not is_armed:
        rep.note = "real deletion not authorized (config/nasprune.toml armed = false): dry run only this round"
    for sc in scopes:
        try:
            units = build_units(sc, list_scope(sc, run, base), base)
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as e:    # one scope failing to list doesn't affect the others
            rep.errors.append(f"{sc.id}: {e}")
            continue
        old = [u for u in units if now - u.newest >= days * DAY]
        info = {"total": len(units), "expired": len(old), "deleted": 0}
        rep.scopes[sc.id] = info
        if units and len(old) == len(units):         # guard against wiping: the whole scope expiring usually means a clock / listing problem
            rep.errors.append(f"{sc.id}: all {len(units)} units expired; refusing to wipe the whole scope (check by hand)")
            continue
        rep.candidates += [{"scope": sc.id, "unit": u.key, "age_days": round(u.age_days(now)), "files": u.files}
                           for u in old]
        if not real or not old:
            continue
        try:
            for i in range(0, len(old), BATCH):
                chunk = old[i:i + BATCH]
                delete_members(sc, [m for u in chunk for m in u.members], run, base)
            after = build_units(sc, list_scope(sc, run, base), base)     # verify after deletion
            left = {u.key for u in after}
            gone = [u for u in old if u.key not in left]
            kept_missing = [u.key for u in units if u not in old and u.key not in left]
            if len(gone) != len(old):
                rep.errors.append(f"{sc.id}: readback after delete still has {len(old) - len(gone)} units")
            if kept_missing:
                rep.errors.append(f"{sc.id}: unexpired units were deleted {kept_missing[:3]}")
            info["deleted"] = len(gone)
            rep.deleted += [u.key for u in gone]
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as e:
            rep.errors.append(f"{sc.id}: {e}")
    return rep


def state_dir() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "nasprune"


def record(rep: Report) -> None:
    """Persist the summary: last-run.json (full list) + history.jsonl (one line per round, shipped by logship)."""
    d = state_dir()
    d.mkdir(parents=True, exist_ok=True)
    full = rep.__dict__.copy()
    (d / "last-run.json").write_text(json.dumps(full, ensure_ascii=False, indent=1), encoding="utf-8")
    with (d / "history.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"at": int(rep.now), "mode": rep.mode, "days": rep.days, "scopes": rep.scopes,
                            "candidates": len(rep.candidates), "deleted": len(rep.deleted),
                            "errors": rep.errors, "note": rep.note}, ensure_ascii=False) + "\n")


def summarize(rep: Report) -> str:
    lines = [f"[{rep.mode}] retention {rep.days} days: {len(rep.candidates)} units expired, {len(rep.deleted)} deleted"]
    lines += [f"  {k}: {v['total']} total, {v['expired']} expired, {v['deleted']} deleted" for k, v in rep.scopes.items()]
    lines += [f"  error: {e}" for e in rep.errors]
    if rep.note:
        lines.append("  " + rep.note)
    return "\n".join(lines)
