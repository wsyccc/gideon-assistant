# -*- coding: utf-8 -*-
"""Claim ledger: which session changed a given path in a shared worktree -- the basis of the commit-hygiene gate
(same idea as dev-harness indexclaims).

## Problem
The coordinating main session and gideon-dev sessions once shared the repo-root worktree: one session's
`git add -A` / `git commit -a` swept another session's uncommitted backlog, progress and code into its own commit --
the commit succeeded and `git status` showed nothing wrong afterwards. Dispatch now gives every item its own worktree
(the real fix); this gate covers sessions that still run in parallel at the repo root (main session + hand-started gideon-dev).

## Rules (block only on positive evidence)
- Record: hooks record `{path: time}` into `.rules-gate/claims/<session>.json` (one per worktree, gitignored) before a
  session writes a file (Claude Write/Edit, shell write targets, Codex / Qwen) and when `backlog` commands write items.
- At commit (commit-msg): if a staged path's **latest** claim belongs to another session within the window -> block and name it.
  No claim -> allow (terminal edits by a human, generated files, unrecognized shell writes). Current session unknown
  (a human committing in a terminal) -> no check.
- Clear on landing: post-commit removes committed paths from every ledger -- a claim only means "whose uncommitted change this is".
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import time
from pathlib import Path

DIR = ".rules-gate/claims"
WINDOW_S = 24 * 3600          # staying staged overnight is normal; claims clear on commit, so a long window never bites committed paths
_SID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _file(root: Path, session: str) -> Path | None:
    if not _SID_RE.match(session or ""):
        return None
    return root / DIR / f"{session}.json"


def _load(f: Path) -> dict[str, float]:
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
        return {str(k): float(v) for k, v in d.items()} if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _rel(root: Path, path: str) -> str | None:
    p = Path(path)
    if not p.is_absolute():
        p = root / p
    try:
        return str(p.resolve().relative_to(root.resolve()))
    except (ValueError, OSError):
        return None


def _update_locked(root: Path, session: str, fn) -> None:
    """Treat read-modify-write of one session's ledger as a critical section (one `fcntl.flock` per session).
    `claim()`, `release()` and `release_if_unchanged()` all go through here: when two processes (e.g. the session is
    still writing while post-commit consumes the same ledger) touch the same file, the later one waits and sees the
    finished content, so neither overwrites the other with a stale snapshot. `fn(current dict) -> new dict`; an empty
    result deletes the file, otherwise it is written atomically (tmp + rename)."""
    d = root / DIR
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{session}.json"
    with open(d / f"{session}.lock", "a+") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            new = fn(_load(f))
            if new:
                tmp = f.with_suffix(f".{os.getpid()}.tmp")
                tmp.write_text(json.dumps(new, ensure_ascii=False), encoding="utf-8")
                tmp.replace(f)
            else:
                f.unlink(missing_ok=True)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _session_ids(root: Path) -> list[str]:
    d = root / DIR
    return sorted(p.stem for p in d.glob("*.json")) if d.is_dir() else []


def claim(root: Path, session: str, paths: list[str], now: float | None = None) -> None:
    """Record "these paths were changed by session". Paths outside the repo and unrecognized sessions are ignored."""
    if not _SID_RE.match(session or ""):
        return
    rels = [r for r in (_rel(root, p) for p in paths) if r and not r.startswith((".git/", ".rules-gate"))]
    if not rels:
        return
    t = time.time() if now is None else now
    _update_locked(root, session, lambda cur: {**cur, **{r: t for r in rels}})


def ledgers(root: Path) -> dict[str, dict[str, float]]:
    """Read-only, lock-free snapshot -- for approximate checks like `foreign()` / `claimed_entries_under()`.
    Anything that modifies ledgers (`release` / `release_if_unchanged`) must lock; never compute on this and write back."""
    d = root / DIR
    return {f.stem: _load(f) for f in sorted(d.glob("*.json"))} if d.is_dir() else {}


def foreign(root: Path, session: str, paths: list[str], now: float | None = None,
            window_s: float = WINDOW_S) -> list[tuple[str, str, float]]:
    """Paths whose latest claim (within the window) belongs to another session -> [(path, session, time)]. Empty session: no check."""
    if not session:
        return []
    t = time.time() if now is None else now
    books = ledgers(root)
    out = []
    for p in paths:
        latest = max(((ts, sid) for sid, b in books.items() if (ts := b.get(p)) is not None), default=None)
        if latest and latest[1] != session and t - latest[0] <= window_s:
            out.append((p, latest[1], latest[0]))
    return out


def claimed_entries_under(root: Path, prefix: str, *, window_s: float = WINDOW_S,
                          now: float | None = None) -> list[tuple[str, float]]:
    """Paths claimed within the window under `prefix` -> deduped (path, claim time), taking the latest time across sessions.
    For gates on directories that are not in git, where the staged diff cannot show changes: since knowledge cards moved
    to the DB, `knowledge/<expert>/` is untracked, so `commitgate.knowledge_sync_problems` reads this ledger instead
    (`knowledge.Store.add/update` calls `claim()` when writing the local cache, regardless of git tracking).
    Timestamps allow CAS on consumption (`release_if_unchanged`): only the entry whose timestamp is unchanged is
    released, so a claim refreshed by another session in the meantime (a genuinely new sync) is not wrongly removed."""
    t = time.time() if now is None else now
    best: dict[str, float] = {}
    for book in ledgers(root).values():
        for p, ts in book.items():
            if p.startswith(prefix) and t - ts <= window_s:
                best[p] = max(ts, best.get(p, ts))
    return sorted(best.items())


def claimed_paths_under(root: Path, prefix: str, *, window_s: float = WINDOW_S,
                        now: float | None = None) -> list[str]:
    """Path-only version of `claimed_entries_under`."""
    return [p for p, _ in claimed_entries_under(root, prefix, window_s=window_s, now=now)]


def claimed_under(root: Path, prefix: str, *, window_s: float = WINDOW_S, now: float | None = None) -> bool:
    """For callers that only ask "is there any" and do not consume claims."""
    return bool(claimed_entries_under(root, prefix, window_s=window_s, now=now))


def refresh_if_present(root: Path, path: str, now: float | None = None) -> bool:
    """If the path is still in some session's ledger (not yet consumed), refresh its timestamp to `now`; the check and
    the write happen under the same per-session lock. The old `is_claimed()` + `claim()` sequence had an unlocked gap in
    which another process (e.g. post-commit) could consume the claim, and the write would then resurrect it.
    -> True if at least one entry was refreshed."""
    t = time.time() if now is None else now
    did = False

    def fn(cur: dict[str, float]) -> dict[str, float]:
        nonlocal did
        if path in cur:
            did = True
            return {**cur, path: t}
        return cur

    for sid in _session_ids(root):
        _update_locked(root, sid, fn)
    return did


def is_claimed(root: Path, path: str) -> bool:
    """Whether this exact path is still in any session's ledger (ignoring timestamps and window). `release` /
    `release_if_unchanged` delete the key on consumption, so "still present" == "not yet consumed by a commit".
    Used by `knowledge.Store.sync()` after a successful replay to decide whether to refresh the claim: a consumed claim
    must not be recreated, or one knowledge sync could earn a second "consumable" credential through an
    offline -> replay cycle and satisfy an unrelated commit."""
    return any(path in b for b in ledgers(root).values())


def release(root: Path, paths: list[str]) -> None:
    """These paths were committed: remove them from every session's ledger regardless of timestamp (post-commit; the
    paths are really in this commit's diff, so there is no concurrent-write concern)."""
    gone = set(paths)
    for sid in _session_ids(root):
        _update_locked(root, sid, lambda cur: {k: v for k, v in cur.items() if k not in gone})


def release_if_unchanged(root: Path, entries: list[tuple[str, float]]) -> None:
    """Consume a snapshot from `claimed_entries_under`: delete only entries whose current timestamp is <= the snapshot's
    (which is the max across sessions). Claims refreshed to a later time during the window stay for future commits.
    `<=` rather than `==` because several sessions may hold older duplicate claims for the same path; the snapshot only
    kept the folded max, and those older duplicates must go too or they would satisfy other commits within the window.
    Locks per session and compares against fresh content, never a stale `ledgers()` snapshot."""
    want = dict(entries)
    for sid in _session_ids(root):
        _update_locked(root, sid, lambda cur: {k: v for k, v in cur.items()
                                               if not (k in want and v <= want[k])})


PENDING_KNOWLEDGE_FILE = "gideon-knowledge-claims-pending.json"


def queue_release(git_dir: Path, entries: list[tuple[str, float]]) -> None:
    """At commit-msg time (`commitgate.check`) we cannot release yet -- the commit object is not written, and if
    `git commit` then fails (ref lock, disk full) the release would be wasted and a retry wrongly blocked. Store the
    snapshot and do the real release in `post_commit`, after the commit has landed. Each call overwrites the whole file
    (no accumulation): this `check()` is the current state and must not merge with a failed earlier attempt."""
    git_dir.mkdir(parents=True, exist_ok=True)
    (git_dir / PENDING_KNOWLEDGE_FILE).write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")


def post_commit(root: Path) -> int:
    """githooks/post-commit: clear claims for the just-committed paths, plus apply the knowledge-claim release queued by
    `queue_release`. Failures never affect the commit (it has already landed)."""
    import subprocess
    try:
        out = subprocess.run(["git", "-C", str(root), "diff-tree", "--no-commit-id", "--name-only", "-r",
                              "--root", "HEAD"], capture_output=True, text=True, check=True).stdout
        release(root, [x for x in out.splitlines() if x])
    except (OSError, subprocess.CalledProcessError):
        pass
    try:
        gd = Path(subprocess.run(["git", "-C", str(root), "rev-parse", "--git-dir"], capture_output=True,
                                 text=True, check=True).stdout.strip())
        if not gd.is_absolute():
            gd = root / gd
        pending = gd / PENDING_KNOWLEDGE_FILE
        if pending.is_file():
            entries = [(str(p), float(t)) for p, t in json.loads(pending.read_text(encoding="utf-8"))]
            release_if_unchanged(root, entries)
            pending.unlink(missing_ok=True)
    except (OSError, subprocess.CalledProcessError, ValueError, TypeError, json.JSONDecodeError):
        pass
    return 0
