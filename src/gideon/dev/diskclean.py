# -*- coding: utf-8 -*-
"""Scheduled local disk cleanup for Gideon. Design doc: `docs/design/diskclean.md`.

Three kinds; only Gideon's own stuff is deleted:
1. **Dispatch worktrees** (`<state dir>/worktrees/bl-*`): backlog item done / dropped for `grace_days`, a registered git worktree,
   `git status --porcelain --ignored=matching` shows only rebuildable caches (`REGENERABLE`), and `HEAD` has no commits missing from every remote branch → `git worktree remove` (⛔ never --force) + delete the
   `dispatch/<id>` branch already merged into origin/main + `git worktree prune`. open / doing / blocked, or unreadable backlog → untouched (blocked ones are reported as "blocked: <blocker>").
   Unpushed commits of a dropped item count as abandoned: record their ids in a backlog note and read it back before deleting; can't record → keep; an unmerged branch isn't deleted.
2. **Allow-listed sweeps** (`config/diskclean.toml [[sweep]]`): only **first-level** entries of the listed dirs, whose name matches `match` and whose newest mtime in the whole tree
   is older than `days`; the dir must be under `ALLOWED_ROOTS` and ⛔ never inside `FORBIDDEN_DIRS`; entries with `PROTECTED_NAMES` in them or their subtree
   (credentials / databases) → not deleted. Symlinks are neither followed nor deleted.
3. **Local service logs** (`log` of this host's services in services.toml): last written ≥ `[logs].days` ago, the logship watermark (same inode, offset == size)
   covers the whole file, no unverified month files in the stage / watermark sizes (= logship's checksum receipt), the Synology reads back ≥ local cumulative bytes for the service,
   and no process in `/proc/*/fd` has it open (a non-root user whose fds can't be read and who can write the file = unjudgeable) → delete.

Each item is rechecked right before deletion (file identity / mtime / open state / worktree clean); if anything changed it stays until the next round.

Each round: first write the whole list to `diskclean/history.jsonl` (plan line) and `last-plan.json`, then delete, then read back each item (path gone,
worktree absent from `git worktree list`, nothing prunable), writing a result line. Dry-run by default; real deletes need `--execute` and
`armed = true`. Local deletion is deterministic: readback "still there" = not deleted (error recorded, rc=1); there is no "unknown".
"""
from __future__ import annotations

import fnmatch
import glob
import json
import os
import re
import shutil
import subprocess
import time
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from .. import config as C

DAY = 86400
MIN_DAYS = 3                   # no retention may go below this (guards against sweeping things in use by mistake)
#: Sweep dirs may only live under these roots (relative to home)
ALLOWED_ROOTS = (".local/state/gideon", "services")
#: Subdirectories of the state dir that are never swept (worktrees follow kind 1's git criteria; face is used by face recognition; db / credentials have separate protection)
FORBIDDEN_DIRS = ("worktrees", "face", "logship", "nasprune", "diskclean")
#: Names that block deletion (on the entry itself or anywhere in its subtree): credentials, databases, env files
PROTECTED_NAMES = (".credentials.json", "credentials.json", ".claude.json", "auth.json", ".env", "gideon.db",
                   "*.pem", "*.key")
ITEM_RE = re.compile(r"^bl-[0-9a-f]{8}$")
PREPUSH_PREFIX = ".gideon-prepush-clean-"   # one-off copies from pushgate._clean_worktree_rerun (leaked if the process is killed)
FINAL = ("done", "dropped")
NAS_TARGET = "nas"
RSYNC_SSH = "ssh -o BatchMode=yes -o ConnectTimeout=10 -o LogLevel=ERROR"

Git = Callable[..., tuple[int, str]]                 # git(cwd, *args) -> (rc, combined output)
RemoteSizes = Callable[[str], dict[str, int]]        # service id -> {file name: bytes}; raises RuntimeError if listing fails
NoteItem = Callable[[str, str], str]                 # (backlog id, note) -> problem (empty = recorded in the backlog DB and read back)


# ---------------------------------------------------------------- Config

@dataclass(frozen=True)
class Sweep:
    id: str
    dirs: tuple[str, ...]
    match: tuple[str, ...]
    days: int
    why: str = ""


@dataclass(frozen=True)
class Conf:
    armed: bool
    grace_days: int
    log_days: int
    sweeps: tuple[Sweep, ...]


def load_conf(root: Path | None = None) -> Conf:
    p = (root or C.REPO_ROOT) / "config" / "diskclean.toml"
    d = tomllib.loads(p.read_text(encoding="utf-8"))
    sw = tuple(Sweep(s["id"], tuple(s["dirs"]), tuple(s["match"]), int(s["days"]), s.get("why", ""))
               for s in d.get("sweep", []))
    conf = Conf(bool(d.get("armed", False)), int(d.get("worktrees", {}).get("grace_days", 3)),
                int(d.get("logs", {}).get("days", 30)), sw)
    check_conf(conf)
    return conf


def check_conf(conf: Conf) -> None:
    """Config self-check: retention floor, unique ids, dirs written as ~/… under an allowed root, no .., not in a forbidden area."""
    if conf.grace_days < MIN_DAYS or conf.log_days < MIN_DAYS:
        raise ValueError(f"worktrees.grace_days / logs.days below the {MIN_DAYS}-day floor")
    seen = set()
    for s in conf.sweeps:
        if s.id in seen:
            raise ValueError(f"duplicate sweep id: {s.id}")
        seen.add(s.id)
        if s.days < MIN_DAYS:
            raise ValueError(f"sweep {s.id} retains {s.days} days, below the {MIN_DAYS}-day floor")
        if not s.match or any("/" in m or not m for m in s.match):
            raise ValueError(f"sweep {s.id}: match may only be a first-level name glob")
        for d in s.dirs:
            _check_dir_pattern(s.id, d)


def _check_dir_pattern(sid: str, d: str) -> None:
    if not d.startswith("~/") or ".." in d.split("/"):
        raise ValueError(f"sweep {sid}: dir must start with ~/ and contain no ..: {d}")
    rel = d[2:]
    root = next((r for r in ALLOWED_ROOTS if rel == r or rel.startswith(r + "/")), None)
    if root is None:
        raise ValueError(f"sweep {sid}: dir is not under an allowed root {ALLOWED_ROOTS}: {d}")
    sub = rel[len(root) + 1:].split("/") if rel != root else []
    if sub and any(ch in sub[0] for ch in "*?["):
        raise ValueError(f"sweep {sid}: no wildcard allowed at the first level under the root: {d}")
    if root == ALLOWED_ROOTS[0] and sub and sub[0] in FORBIDDEN_DIRS:
        raise ValueError(f"sweep {sid}: dir is inside a never-swept subdirectory: {d}")


# ---------------------------------------------------------------- Helpers

def tree_stat(p: Path) -> tuple[float, int, list[str]]:
    """(newest mtime in the tree, total bytes, relative paths in the subtree matching protected names). Symlinks not followed; non-empty dirs ignore their own mtime."""
    st = p.lstat()
    if not p.is_dir() or p.is_symlink():
        return st.st_mtime, st.st_size, ([p.name] if _protected(p.name) else [])
    newest, size, prot, has_file = 0.0, 0, [], False
    for dp, dns, fns in os.walk(p, followlinks=False):
        for n in dns + fns:
            q = Path(dp) / n
            try:
                s = q.lstat()
            except OSError:
                continue
            if _protected(n):
                prot.append(str(q.relative_to(p)))
            if n in fns or q.is_symlink():
                has_file = True
                newest = max(newest, s.st_mtime)
                size += s.st_size
            elif not os.listdir(q):            # empty subdirectory uses its own mtime
                newest = max(newest, s.st_mtime)
    if not has_file:
        newest = max(newest, st.st_mtime)
    return newest, size, prot


def _protected(name: str) -> bool:
    return any(fnmatch.fnmatchcase(name, pat) for pat in PROTECTED_NAMES)


def _inside(p: Path, home: Path, strict: bool = True) -> bool:
    """p (after resolving symlinks) is under an allowed root and not in a forbidden area; with strict=False the root itself counts too (a sweep dir may be the root)."""
    try:
        rp = p.resolve()
    except OSError:
        return False
    for r in ALLOWED_ROOTS:
        base = (home / r).resolve()
        if (rp == base and not strict) or base in rp.parents:
            sub = rp.relative_to(base).parts
            return not (r == ALLOWED_ROOTS[0] and sub and sub[0] in FORBIDDEN_DIRS)
    return False


@dataclass(frozen=True)
class OpenFiles:
    """Files open by local processes. blind_uids = users with processes whose fds can't be read (insufficient permissions); files they can write are "unjudgeable"."""
    paths: frozenset
    blind_uids: frozenset = frozenset()


def open_files() -> OpenFiles | None:
    """Read /proc/*/fd; no /proc (non-Linux) → None, which callers treat as "unjudgeable" and don't delete.
    Unreadable fds of root (uid 0) processes are not a blind spot: Gideon services all run as this user (services.toml) and root doesn't write these logs."""
    proc = Path("/proc")
    if not proc.is_dir():
        return None
    out: set[str] = set()
    blind: set[int] = set()
    for pid in proc.iterdir():
        if not pid.name.isdigit():
            continue
        try:
            fds = list((pid / "fd").iterdir())
        except FileNotFoundError:
            continue                            # process just exited
        except OSError:
            try:
                uid = pid.stat().st_uid
            except OSError:
                continue
            if uid != 0:
                blind.add(uid)
            continue
        for fd in fds:
            try:
                out.add(os.readlink(fd))
            except OSError:
                continue
    return OpenFiles(frozenset(out), frozenset(blind))


def _can_write(uid: int, st: os.stat_result) -> bool:
    import grp
    import pwd
    if st.st_mode & 0o002:
        return True
    if uid == st.st_uid:
        return bool(st.st_mode & 0o200)
    if st.st_mode & 0o020:
        try:
            g = grp.getgrgid(st.st_gid)
            name = pwd.getpwuid(uid).pw_name
            return name in g.gr_mem or pwd.getpwuid(uid).pw_gid == st.st_gid
        except KeyError:
            return True                         # unrecognized = unjudgeable, assume writable
    return False


def open_problem(p: Path, st: os.stat_result, of: OpenFiles | None) -> str:
    """Open by a process / unjudgeable → reason; empty string = confirmed nobody has it open."""
    if of is None:
        return "can't tell whether a process has it open"
    if str(p) in of.paths or str(p.resolve()) in of.paths:
        return "a process has it open"
    blind = [u for u in of.blind_uids if _can_write(u, st)]
    if blind:
        return f"users {blind[:3]} have processes with unreadable fds and can write this file; unjudgeable"
    return ""


# ---------------------------------------------------------------- Report

@dataclass
class Report:
    mode: str                                     # dry-run / executed
    now: float
    candidates: list = field(default_factory=list)   # {kind, id, path, age_days, bytes}
    kept: list = field(default_factory=list)          # reasons worktrees / logs were kept {kind, path, why}
    deleted: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    note: str = ""

    def freed(self) -> int:
        gone = set(self.deleted)
        return sum(c["bytes"] for c in self.candidates if c["path"] in gone)


def _cand(rep: Report, kind: str, sid: str, p: Path, newest: float, size: int, now: float) -> None:
    rep.candidates.append({"kind": kind, "id": sid, "path": str(p), "age_days": round((now - newest) / DAY, 1),
                           "bytes": size})


# ---------------------------------------------------------------- Kind 2: allow-listed sweeps

def plan_sweeps(conf: Conf, rep: Report, home: Path, now: float, git: Git | None = None,
                reg: set[str] | frozenset = frozenset()) -> None:
    for s in conf.sweeps:
        dirs = sorted({Path(x) for d in s.dirs for x in glob.glob(str(home / d[2:]))})
        for d in dirs:
            if d.is_symlink() or not d.is_dir() or not _inside(d, home, strict=False):
                continue
            for e in sorted(d.iterdir()):
                if e.is_symlink() or not any(fnmatch.fnmatchcase(e.name, m) for m in s.match):
                    continue
                if _protected(e.name) or not _inside(e, home):
                    continue
                try:
                    newest, size, prot = tree_stat(e)
                except OSError as ex:
                    rep.errors.append(f"{s.id}: cannot read {e}: {ex}")
                    continue
                if prot:
                    rep.kept.append({"kind": s.id, "path": str(e), "why": f"protected files in subtree {prot[:3]}"})
                    continue
                if now - newest < s.days * DAY:
                    continue
                nested = sorted(r for r in reg if r == str(e) or r.startswith(str(e) + "/"))
                why = ""
                for n in nested:                   # contains registered git worktrees (review's at-<sha>): delete only if clean and commits reachable
                    w = _clean_and_pushed(git, Path(n), ("--remotes", "--branches")) if git else "unjudgeable"
                    if w:
                        why = f"nested worktree {n} {w}"
                        break
                if not why:
                    covered = {str(Path(n) / ".git") for n in nested}
                    stray = [g for g in _git_dirs(e) if g not in covered]
                    if stray:
                        why = f"contains git repos not in the worktree registry {stray[:2]} (needs a human)"
                if why:
                    rep.kept.append({"kind": s.id, "path": str(e), "why": why})
                    continue
                _cand(rep, s.id, s.id, e, newest, size, now)
                rep.candidates[-1]["newest"] = newest
                if nested:
                    rep.candidates[-1]["nested"] = nested
    _dedupe(rep)


def _git_dirs(p: Path) -> list[str]:
    """Every entry named .git in the subtree (file = worktree, dir = repo)."""
    if not p.is_dir() or p.is_symlink():
        return []
    out = []
    for dp, dns, fns in os.walk(p, followlinks=False):
        if ".git" in dns or ".git" in fns:
            out.append(str(Path(dp) / ".git"))
        if ".git" in dns:
            dns.remove(".git")
    return out


def _dedupe(rep: Report) -> None:
    """An entry selected by several sweeps is kept once; descendants of an entry already listed are dropped (when both projects and projects/* are listed)."""
    seen: set[str] = set()
    out = []
    for c in sorted(rep.candidates, key=lambda c: len(c["path"])):
        p = c["path"]
        if p in seen or any(p.startswith(s + "/") for s in seen):
            continue
        seen.add(p)
        out.append(c)
    rep.candidates[:] = out


def remove_path(p: Path) -> None:
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(p)
    else:
        p.unlink()


# ---------------------------------------------------------------- Kind 1: worktrees

def git_runner(timeout: int = 120) -> Git:
    def run(cwd: Path, *args: str) -> tuple[int, str]:
        try:
            p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as e:
            return 1, str(e)
        return p.returncode, (p.stdout + p.stderr).strip()
    return run


def registered_worktrees(git: Git, repo: Path) -> tuple[set[str], list[str]]:
    """(registered worktree paths, prunable paths); raises RuntimeError if the list fails."""
    rc, out = git(repo, "worktree", "list", "--porcelain")
    if rc != 0:
        raise RuntimeError(f"git worktree list failed: {out[:200]}")
    paths, prunable, cur = set(), [], ""
    for ln in out.splitlines():
        if ln.startswith("worktree "):
            cur = ln[9:]
            paths.add(cur)
        elif ln.startswith("prunable"):
            prunable.append(cur)
    return paths, prunable


def _age_days(iso: str, now: float) -> float | None:
    try:
        return (now - datetime.fromisoformat(iso).timestamp()) / DAY
    except (TypeError, ValueError):
        return None


def _dirty(git: Git, d: Path) -> str:
    """Uncommitted changes / ignored non-cache files in the worktree → reason; clean → empty string."""
    rc, out = git(d, "status", "--porcelain", "--ignored=matching")
    if rc != 0:
        return f"git status failed: {out[:80]}"
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if any(not ln.startswith("!! ") for ln in lines):
        return "has uncommitted changes"
    odd = [ln[3:] for ln in lines if not _regenerable(ln[3:])]
    if odd:                                     # git worktree remove deletes ignored files too: only rebuildable caches pass
        return f"has ignored non-cache files {odd[:3]}"
    return ""


def _unpushed(git: Git, d: Path, refs: tuple[str, ...]) -> tuple[list[str] | None, str]:
    """(commit ids on HEAD not reachable from refs, newest first; None and reason if it can't be judged)."""
    rc, out = git(d, "rev-list", "HEAD", "--not", *refs)
    shas = out.split()
    if rc != 0 or any(len(x) != 40 or any(ch not in "0123456789abcdef" for ch in x) for x in shas):
        return None, f"can't tell whether there are unpushed commits: {out[:80]}"
    return shas, ""


def _clean_and_pushed(git: Git, d: Path, refs: tuple[str, ...], abandon: list[str] | None = None) -> str:
    """Worktree clean and every HEAD commit reachable from refs (--remotes / --branches) → empty string; otherwise the reason to keep it.
    abandon = a dropped item's unpushed commits treated as abandoned: the unpushed ones must be exactly these (more appeared after listing → keep)."""
    if why := _dirty(git, d):
        return why
    shas, why = _unpushed(git, d, refs)
    if shas is None:
        return why
    if abandon is not None:
        if shas != abandon:
            return f"unpushed commits changed since listing (now {len(shas)})"
        loose, why = _unpushed(git, d, (*refs, "--branches"))
        if loose is None:
            return why
        # abandoned commits must still hang on a local branch: removing the worktree drops HEAD's reflog too and detached commits get gc'd ("recoverable" would be false)
        return f"{len(loose)} abandoned commits are on no local branch (unrecoverable if deleted, check by hand)" if loose else ""
    return f"has {len(shas)} unpushed commits" if shas else ""


def abandon_note(item_id: str, shas: list[str]) -> str:
    """Backlog note recorded before deleting a dropped item's worktree (full ids, so they can still be found in the branch / reflog)."""
    return (f"[abandoned commits] disk clean is deleting this dropped item's worktree; recorded first: {len(shas)} commits not on origin/main: "
            f"{' '.join(shas)} (local branch dispatch/{item_id} isn't merged into main and is kept)")


def kept_why(it) -> str:
    """Why a not done / dropped worktree is kept: blocked gives "blocked: <blocker>" (first sentence of the last block reason),
    others "in progress" — the report's blocked list holds only really blocked ones."""
    status = getattr(it, "status", "") or "?"
    if status != "blocked":
        return f"in progress ({status})"
    from .unblock import last_block, point_of
    lb = last_block(it) if getattr(it, "log", None) else None
    return "blocked: " + (point_of(lb[2]) if lb else "reason not recorded")


#: Things in a worktree ignored by .gitignore but rebuildable / with their source of truth elsewhere (git worktree remove deletes them too)
REGENERABLE = ("__pycache__/", ".pytest_cache/", ".mypy_cache/", ".rules-gate/", "planning/backlog/", "knowledge/")


def _regenerable(rel: str) -> bool:
    """One `git status --ignored` entry: cache dirs (__pycache__/ etc. at any depth), *.pyc, local caches of backlog / knowledge cards (source of truth in the Synology DB)."""
    rel = rel.strip('"')
    if rel.endswith(".pyc") or rel.endswith(".egg-info/"):
        return True
    return any(rel == r or rel.endswith("/" + r) for r in REGENERABLE[:3]) or rel in REGENERABLE[3:]


def final_at(it) -> str:
    """Time of the item's last done / drop (from the log); else updated. ⛔ Using updated directly: the abandon note recorded before deletion refreshes it,
    and a failed delete would wait another grace period."""
    for e in reversed(getattr(it, "log", None) or []):
        if str(e.get("text", "")).startswith(("done", "drop")):
            return str(e.get("at", ""))
    return getattr(it, "updated", "")


def _only_rules_gate(d: Path) -> bool:
    """Leftover written back by hooks after dispatch removed the worktree: the dir contains only .rules-gate/."""
    try:
        names = [e.name for e in d.iterdir()]
    except OSError:
        return False
    return names == [".rules-gate"] and (d / ".rules-gate").is_dir() and not (d / ".rules-gate").is_symlink()


def plan_worktrees(conf: Conf, rep: Report, base: Path, repo: Path, git: Git, reg: set[str],
                   get_item: Callable[[str], object], now: float) -> None:
    """Dispatch worktrees (bl-*) by backlog status; leaked one-off detached .gideon-prepush-clean-* from pre-push diagnostics by age."""
    if not base.is_dir():
        return
    here = repo.resolve()
    for d in sorted(base.iterdir()):
        if not d.is_dir() or d.is_symlink():
            continue

        def keep(why: str, d=d) -> None:
            rep.kept.append({"kind": "worktree", "path": str(d), "why": why})
        registered = str(d) in reg or str(d.resolve()) in reg
        if d.resolve() == here:
            keep("the worktree this cleanup is running in")
            continue
        if d.name.startswith(PREPUSH_PREFIX):
            try:
                newest = tree_stat(d)[0]
            except OSError:
                continue
            if now - newest < conf.grace_days * DAY:
                continue                       # a pre-push may be using it right now
            why = _clean_and_pushed(git, d, ("--remotes", "--branches")) if registered else "not a registered git worktree (needs a human)"
            if why:
                keep(why)
                continue
            rep.candidates.append({"kind": "worktree", "id": d.name, "path": str(d), "refs": ["--remotes", "--branches"],
                                   "age_days": round((now - newest) / DAY, 1), "bytes": _du(d)})
            continue
        if not ITEM_RE.match(d.name):
            continue
        try:
            it = get_item(d.name)
        except Exception as e:             # backlog unreadable (DB down / no such item) = unjudgeable, never touched
            keep(f"backlog item unreadable: {str(e)[:80]}")
            continue
        status = getattr(it, "status", "")
        if status not in FINAL:
            keep(kept_why(it))
            continue
        age = _age_days(final_at(it), now)
        if age is None or age < conf.grace_days:
            keep(f"backlog item {status} for less than {conf.grace_days} days")
            continue
        if not registered:
            if _only_rules_gate(d):
                rep.candidates.append({"kind": "leftover", "id": d.name, "path": str(d), "age_days": round(age, 1),
                                       "bytes": _du(d), "newest": tree_stat(d)[0]})
            else:
                keep("not a registered git worktree (needs a human)")
            continue
        abandon: list[str] | None = None
        if status == "dropped":                # dropped item: unpushed commits weren't meant to be pushed, delete as abandoned (noted in the backlog first)
            abandon, _ = _unpushed(git, d, ("--remotes",))
        why = _clean_and_pushed(git, d, ("--remotes",), abandon or None)
        if why:
            keep(why)
            continue
        rep.candidates.append({"kind": "worktree", "id": d.name, "path": str(d), "age_days": round(age, 1),
                               "bytes": _du(d), **({"abandon": abandon} if abandon else {})})


def _du(p: Path) -> int:
    n = 0
    for dp, _, fns in os.walk(p, followlinks=False):
        for f in fns:
            try:
                n += (Path(dp) / f).lstat().st_size
            except OSError:
                pass
    return n


def remove_worktree(git: Git, repo: Path, d: Path) -> str:
    """Remove one worktree (⛔ never --force) and its branch already merged into origin/main. Returns the problem (empty = removed)."""
    rc, out = git(repo, "worktree", "remove", str(d))
    if rc != 0:
        return f"git worktree remove failed: {out[:160]}"
    br = f"dispatch/{d.name}"
    if git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{br}")[0] == 0:
        if git(repo, "merge-base", "--is-ancestor", br, "origin/main")[0] == 0:
            rc, out = git(repo, "branch", "-D", br)
            if rc != 0:
                return f"branch {br} not deleted: {out[:120]}"
    return ""


# ---------------------------------------------------------------- Kind 3: local service logs

def rsync_remote_sizes(host: str) -> RemoteSizes:
    from .nasprune import _LINE

    def run(sid: str) -> dict[str, int]:
        src = f"{NAS_TARGET}:logs/gideon/{host}/{sid}/"
        p = subprocess.run(["rsync", "-e", RSYNC_SSH, "--list-only", src], capture_output=True, text=True,
                           timeout=300)
        if p.returncode != 0:
            raise RuntimeError(f"listing {src} failed rc={p.returncode}: {p.stderr.strip()[:160]}")
        out = {}
        for ln in p.stdout.splitlines():
            m = _LINE.match(ln)
            if m and m.group(1).startswith("-"):
                out[m.group(9)] = int(m.group(2).replace(",", ""))
        return out
    return run


def _month(t: float) -> str:
    from datetime import timezone
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m")     # same as logship.month_of (UTC month)


def plan_logs(conf: Conf, rep: Report, logs: dict[str, Path], offsets: dict, stage: Path,
              remote: RemoteSizes, opened: OpenFiles | None, now: float) -> None:
    """Evidence that the Synology has a complete copy = logship's verified receipt: the watermark covers the whole file (same inode, offset == size), and this service has
    no remaining month files in the stage / no entries in watermark sizes (logship deletes stage month files and pops sizes only after a clean `--checksum` verify).
    The Synology listing is only a readback cross-check (the service's files exist, cumulative bytes ≥ local), never judged on size alone."""
    for sid, p in sorted(logs.items()):
        try:
            st = p.lstat()
        except OSError:
            continue
        if p.is_symlink() or not p.is_file() or now - st.st_mtime < conf.log_days * DAY:
            continue

        def keep(why: str, p=p) -> None:
            rep.kept.append({"kind": "log", "path": str(p), "why": why})
        ent = offsets.get(sid, {})
        if ent.get("ino") != st.st_ino or ent.get("offset") != st.st_size:
            keep("logship watermark doesn't cover the whole file")
            continue
        pend = sorted(f.name for f in (stage / sid).iterdir()) if (stage / sid).is_dir() else []
        if pend or ent.get("sizes"):
            keep(f"stage still has unverified month files {(pend or sorted(ent.get('sizes', {})))[:3]}")
            continue
        why = open_problem(p, st, opened)
        if why:
            keep(why)
            continue
        try:
            rs = remote(sid)
        except (RuntimeError, OSError, subprocess.SubprocessError) as e:
            keep(f"Synology readback failed: {str(e)[:120]}")
            continue
        if sum(rs.values()) < st.st_size:
            keep(f"Synology cumulative {sum(rs.values())} bytes < local {st.st_size}")
            continue
        last = {_month(st.st_mtime + h * 3600) for h in (0, 3)}   # the last bytes ship in the round after the final write (within half an hour)
        if not any(rs.get(f"{m}.log", 0) > 0 for m in last):
            keep(f"Synology has no file for the month of the last write {sorted(last)}")
            continue
        _cand(rep, "log", sid, p, st.st_mtime, st.st_size, now)
        rep.candidates[-1]["stat"] = [st.st_ino, st.st_size, st.st_mtime]


# ---------------------------------------------------------------- One round

def armed(root: Path | None = None) -> bool:
    try:
        return load_conf(root).armed
    except (OSError, ValueError, KeyError):
        return False


def state_dir() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "diskclean"


def _log_line(kind: str, rep: Report, extra: dict | None = None) -> None:
    d = state_dir()
    d.mkdir(parents=True, exist_ok=True)
    row = {"at": int(rep.now), "kind": kind, "mode": rep.mode, **(extra or {})}
    with (d / "history.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def run_once(*, conf: Conf | None = None, home: Path | None = None, repo: Path | None = None,
             worktree_base: Path | None = None, git: Git | None = None,
             get_item: Callable[[str], object] | None = None, logs: dict[str, Path] | None = None,
             offsets: dict | None = None, stage: Path | None = None, remote: RemoteSizes | None = None,
             opened: Callable[[], OpenFiles | None] = open_files, now: float | None = None, execute: bool = False,
             record: bool = True, note_item: NoteItem | None = None) -> Report:
    """One round: build the list → log it → (really delete) item by item → read back. Every dependency is injectable; defaults use production locations."""
    conf = conf or load_conf()
    home = home or Path.home()
    repo = repo or C.REPO_ROOT
    now = time.time() if now is None else now
    git = git or git_runner()
    real = execute and conf.armed
    rep = Report("executed" if real else "dry-run", now)
    if execute and not conf.armed:
        rep.note = "real deletion not authorized (config/diskclean.toml armed = false): dry run only this round"
    if worktree_base is None:
        from .dispatch import worktree_bases
        bases = worktree_bases()          # old location + the ones on the external drive (machines with a registered location)
    else:
        bases = [worktree_base]
    if get_item is None:
        from .backlog import Backlog
        bl = Backlog(repo)
        get_item = bl.get
        note_item = note_item or backlog_noter(bl)
    prunable: list[str] = []
    try:
        reg, prunable = registered_worktrees(git, repo)
    except RuntimeError as e:                  # registry unlistable: worktrees untouched, and sweeps skip anything that might be a worktree
        rep.errors.append(f"worktree: {e}")
        reg = None
    if reg is not None:
        from . import scratch as SC
        legacy = bases[0]
        for base in bases:
            if base != legacy and SC.listdir_guard(base) is None:    # external drive unreadable (hung): skip this dir, ⛔ letting cleanup get stuck in it
                rep.errors.append(f"worktree: {base} on the external drive is unreadable (hung / not mounted), skipped this round")
                continue
            plan_worktrees(conf, rep, base, repo, git, reg, get_item, now)
    plan_sweeps(conf, rep, home, now, git if reg is not None else None, reg or set())
    if logs is None:
        from . import logship as L
        from ..hostid import host_id
        host = host_id()
        logs = L.service_logs(host)
        offsets = L._load_json(L.ship_dir() / "offsets.json") if offsets is None else offsets
        stage = stage or L.ship_dir() / "stage" / host
        remote = remote or rsync_remote_sizes(host)
    plan_logs(conf, rep, logs, offsets or {}, stage or Path("/nonexistent"), remote or (lambda s: {}),
              opened(), now)
    if record:
        d = state_dir()
        d.mkdir(parents=True, exist_ok=True)
        (d / "last-plan.json").write_text(json.dumps(rep.__dict__, ensure_ascii=False, indent=1), encoding="utf-8")
        _log_line("plan", rep, {"candidates": rep.candidates, "kept": len(rep.kept), "errors": rep.errors})
    if real:
        _execute(rep, repo, git, opened, had_prunable=bool(prunable), get_item=get_item, note_item=note_item)
    if record:
        _log_line("result", rep, {"deleted": rep.deleted, "freed": rep.freed(), "errors": rep.errors,
                                  "note": rep.note})
    return rep


def backlog_noter(bl) -> NoteItem:
    """Record a note on the backlog item and read it back from the source of truth (in outbox but not DB = not recorded). Identical note already there → not recorded again."""
    def note(item_id: str, text: str) -> str:
        def landed(rb) -> bool:
            return rb is not None and any(str(e.get("text", "")) == "note:" + text for e in rb.log)
        try:
            if landed(bl.read_back(item_id)):
                return ""
            bl.transition(item_id, "note", text)
            rb = bl.read_back(item_id)
        except Exception as e:                 # broad on purpose — can't record = don't delete, reason goes to errors
            return str(e)[:160]
        return "" if landed(rb) else "backlog DB didn't read back this note"
    return note


def recheck(c: dict, git: Git, opened: Callable[[], OpenFiles | None],
            get_item: Callable[[str], object] | None = None) -> str:
    """Recheck before deleting (between listing and deleting someone may have modified / opened it / put things into the worktree); empty string = still delete."""
    p = Path(c["path"])
    if c["kind"] in ("worktree", "leftover") and ITEM_RE.match(p.name):
        try:                                   # the backlog item may have been reopened / re-dispatched since listing
            st = getattr(get_item(p.name), "status", "") if get_item else ""
        except Exception as e:                 # backlog unreadable (DB down / no such item) = unjudgeable
            return f"backlog item unreadable: {str(e)[:80]}"
        if st not in FINAL or (c.get("abandon") and st != "dropped"):
            return f"backlog item became {st or '?'}"
    if c["kind"] == "worktree":
        return _clean_and_pushed(git, p, tuple(c.get("refs", ("--remotes",))), c.get("abandon"))
    if c["kind"] == "log":
        try:
            st = p.lstat()
        except OSError as e:
            return f"unreadable: {e}"
        if [st.st_ino, st.st_size, st.st_mtime] != c.get("stat"):
            return "modified after listing"
        return open_problem(p, st, opened())
    try:
        newest, _, prot = tree_stat(p)
    except OSError as e:
        return f"unreadable: {e}"
    if prot:
        return f"protected files appeared after listing {prot[:2]}"
    if newest > c.get("newest", 0):
        return "modified after listing"
    covered = {str(Path(n) / ".git") for n in c.get("nested", [])}
    stray = [g for g in _git_dirs(p) if g not in covered]
    if stray:
        return f"git repos / worktrees appeared after listing {stray[:2]}"
    for n in c.get("nested", []):
        w = _clean_and_pushed(git, Path(n), ("--remotes", "--branches"))
        if w:
            return f"nested worktree {n} {w}"
    return ""


def _execute(rep: Report, repo: Path, git: Git, opened: Callable[[], OpenFiles | None] = open_files,
             had_prunable: bool = False, get_item: Callable[[str], object] | None = None,
             note_item: NoteItem | None = None) -> None:
    touched_git = had_prunable                 # prune prunable entries that were already in the registry (dirs deleted long ago) too
    failed: set[str] = set()

    def fail(c: dict, msg: str) -> None:
        failed.add(c["path"])
        rep.errors.append(f"{c['id']}: {msg}")
    skipped: set[str] = set()
    for c in rep.candidates:
        p = Path(c["path"])
        why = recheck(c, git, opened, get_item)
        if why:                                # no longer deletable: keep it, not an error; rejudged next round
            skipped.add(c["path"])
            rep.kept.append({"kind": c["kind"], "path": c["path"], "why": "pre-delete recheck: " + why})
            continue
        if c["kind"] == "worktree":
            if c.get("abandon"):               # record the abandoned commit ids in the backlog and read back first; can't record → don't delete (nobody would know what was lost)
                prob = note_item(c["id"], abandon_note(c["id"], c["abandon"])) if note_item else "no way to record a backlog note"
                if prob:
                    fail(c, f"abandoned commits not recorded in the backlog, not deleted: {prob[:120]}")
                    continue
            touched_git = True
            prob = remove_worktree(git, repo, p)
            if prob:
                fail(c, prob)
            continue
        bad = ""
        for n in c.get("nested", []):          # first detach nested worktrees the git way (⛔ never --force), then delete the whole dir
            touched_git = True
            rc, out = git(repo, "worktree", "remove", n)
            if rc != 0:
                bad = f"nested worktree {n} could not be removed: {out[:120]}"
                break
        if bad:
            fail(c, bad)
            continue
        try:
            remove_path(p)
        except OSError as e:
            fail(c, f"error deleting {p}: {e}")
    from . import scratch as SC
    pruned = SC.safe_to_prune()
    if touched_git and not pruned:
        rep.errors.append("external drive not mounted: skipping git worktree prune (registrations of worktrees on it would be removed as stale, orphaning them when it returns)")
    elif touched_git:
        rc, out = git(repo, "worktree", "prune")
        if rc != 0:
            rep.errors.append(f"git worktree prune failed: {out[:160]}")
    # Readback: path gone; worktrees (including nested) absent from the registry; nothing prunable
    reg: set[str] = set()
    try:
        reg, prunable = registered_worktrees(git, repo)
        if prunable and pruned:
            rep.errors.append(f"git worktree list still has prunable entries: {prunable[:3]}")
    except RuntimeError as e:
        if touched_git:
            rep.errors.append(f"reading back the worktree list failed: {e}")
    for c in rep.candidates:
        if c["path"] in skipped:
            continue
        p = Path(c["path"])
        still = [n for n in [c["path"], *c.get("nested", [])] if n in reg]
        if not os.path.lexists(p) and not still:
            rep.deleted.append(c["path"])
        elif c["path"] not in failed:
            rep.errors.append(f"{c['id']}: readback after delete: {p} still present" + (f" (still registered {still[:2]})" if still else ""))


def summarize(rep: Report) -> str:
    by: dict[str, list] = {}
    for c in rep.candidates:
        by.setdefault(c["kind"], []).append(c)
    lines = [f"[{rep.mode}] {len(rep.candidates)} to delete, {len(rep.deleted)} deleted, {rep.freed() / 1e6:.1f} MB freed"]
    for k, cs in by.items():
        lines.append(f"  {k}: {len(cs)} items {sum(c['bytes'] for c in cs) / 1e6:.1f} MB")
    wk = [k for k in rep.kept if k["kind"] == "worktree"]
    stuck = [k for k in wk if k["why"].startswith("blocked: ")]
    if stuck:                                  # only really blocked items, each with its blocker
        lines.append(f"  {len(stuck)} blocked: " + "; ".join(f"{Path(k['path']).name} {k['why'][9:]}" for k in stuck[:12]))
    busy = [k for k in wk if k["why"].startswith("in progress")]
    other = [k for k in wk if k not in stuck and k not in busy]
    if busy:
        lines.append(f"  {len(busy)} worktrees in progress (untouched)")
    if other:
        lines.append(f"  {len(other)} worktrees kept: " + "; ".join(f"{Path(k['path']).name} {k['why']}" for k in other[:12]))
    ab = [c for c in rep.candidates if c.get("abandon")]
    if ab:
        lines.append("  dropped items deleted as abandoned: " + "; ".join(
            f"{c['id']} {len(c['abandon'])} commits not on main" + (" recorded in the backlog note" if c["path"] in rep.deleted else " (recorded in the backlog note before deletion)")
            for c in ab))
    lines += [f"  error: {e}" for e in rep.errors]
    if rep.note:
        lines.append("  " + rep.note)
    return "\n".join(lines)
