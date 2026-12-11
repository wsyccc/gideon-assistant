# -*- coding: utf-8 -*-
"""Runtime hosts' (server / Rusty / later Friday) Gideon clones auto-follow main and deploy after catching up.

Borrows the "fast-forward when main is behind" half of the MacBook's git-autoreset:
- on main with a clean worktree (no tracked-file changes) -> `git pull --ff-only`;
- dirty worktree -> do not pull, record `dirty` (runtime hosts should have no edits; the check-in watchdog fixing
  coordinates can cause this, and gideon-dev must commit it into the repo);
- not on main -> only `git fetch origin main:main`, leaving the working branch alone;
- new commits pulled -> run `bin/gideon-venv ensure` if deps or Python version changed, then a **separate process**
  `bin/gideon-dev deploy apply --since <pre-pull sha>` (installs only this host's registered jobs; this process still
  holds pre-pull code in memory). `--since` lets the new process (running new code) compute what the pull touched and
  swap resident components whose code changed: restart pm2 services; drain the dispatch queue (if busy it finishes the
  current item and exits, the next tick resumes on new code; idle needs nothing). Logic in `deploy.reload_stale` /
  `dispatch.request_reload` (same idea as dev-harness fleetrestart; motivated by a server queue running stale code
  that did not recognize kind=ops).
State lives in `~/.local/state/gideon/deploy/autosync.json`. Runtime hosts only; the MacBook is a dev machine.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Callable

from .. import config as C

STATE = Path(os.path.expanduser("~/.local/state/gideon/deploy/autosync.json"))
VENV_INPUTS = (".python-version", "requirements-dev.txt", "requirements-runtime.txt")


def _git(root: Path, run, *args) -> tuple[int, str]:
    p = run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=120)
    return p.returncode, (p.stdout or "").strip()


def autosync(root: Path | None = None, *, run: Callable = subprocess.run, apply: Callable | None = None) -> dict:
    root = root or C.REPO_ROOT
    out: dict = {"at": time.time(), "action": "none"}
    rc, branch = _git(root, run, "rev-parse", "--abbrev-ref", "HEAD")
    if rc:
        return {**out, "action": "error", "detail": "not a git repo"}
    if (root / ".git" / "index.lock").exists():
        return {**out, "action": "skip", "detail": "a git operation is in progress on this host"}
    if branch != "main":
        rc, _ = _git(root, run, "fetch", "-q", "origin", "main:main")
        return {**out, "action": "fetch-main-ref" if rc == 0 else "error", "branch": branch}
    _, dirty = _git(root, run, "status", "--porcelain", "-uno")
    if dirty:
        return {**out, "action": "dirty", "detail": dirty.splitlines()[:10]}
    _, before = _git(root, run, "rev-parse", "HEAD")
    rc, _ = _git(root, run, "pull", "--ff-only", "-q")
    if rc:
        return {**out, "action": "error", "detail": "pull --ff-only failed (remote rewritten?)"}
    _, after = _git(root, run, "rev-parse", "HEAD")
    if before == after:
        return _reload_outdated(root, run, apply, out)
    out.update(action="pulled", before=before[:8], after=after[:8])
    _, changed = _git(root, run, "diff", "--name-only", before, after)
    if any(f in VENV_INPUTS for f in changed.splitlines()):
        p = run([str(root / "bin" / "gideon-venv"), "ensure"], capture_output=True, text=True, timeout=1800)
        out["venv"] = p.returncode
    if apply is None:
        # Never import deploy and apply in this process: it started before the pull and holds old code, which would
        # install new registrations with old logic (a new cron line once shipped without its health stamp this way).
        # Spawn a new process on the pulled code. --since before: the new process computes this pull's diff itself and
        # handles resident components whose code changed (pm2 restart / dispatch queue drain, see deploy.reload_stale).
        p = run([str(root / "bin" / "gideon-dev"), "deploy", "apply", "--since", before],
                capture_output=True, text=True, timeout=600, cwd=str(root))
        out["deploy"] = [ln for ln in (p.stdout or "").splitlines() if ln.strip() and not ln.startswith("  [")]
        if p.returncode:
            out.update(action="error", detail=f"deploy apply rc={p.returncode}:{(p.stderr or '').strip()[-300:]}")
    else:
        out["deploy"] = apply()
    return _reload_outdated(root, run, apply, out)


def _reload_outdated(root: Path, run, apply, out: dict) -> dict:
    """Every round (pulled or not) spawn a process to compare running service versions vs the repo's latest and swap
    stale ones. Catches pulls done by other sessions / dispatch / the main session (empty diff this round). Skipped when
    `apply` is injected (tests)."""
    if apply is not None:
        return out
    p = run([str(root / "bin" / "gideon-dev"), "deploy", "reload"], capture_output=True, text=True,
            timeout=600, cwd=str(root))
    out["reload"] = [ln for ln in (p.stdout or "").splitlines() if ln.strip()]
    if p.returncode and out["action"] != "error":
        out.update(action="error", detail=f"deploy reload rc={p.returncode}:{(p.stderr or p.stdout or '').strip()[-300:]}")
    return out


DIRTY_ALERT_AFTER_S = 30 * 60          # bl-60a0343c


def dirty_files(root: Path, run: Callable | None = None) -> list[str]:
    """Changed tracked paths in the main tree; unreadable -> empty (for dispatch root-cause hints). `run` defaults to
    subprocess.run looked up at call time (never as a default argument: if subprocess.run is patched at first import,
    the fake would be bound forever)."""
    try:
        p = (run or subprocess.run)(["git", "-C", str(root), "status", "--porcelain", "-uno"], capture_output=True, text=True, timeout=30)
        return [ln[3:].strip() for ln in (p.stdout or "").splitlines() if ln.strip()]
    except (subprocess.SubprocessError, OSError):
        return []


def _who(files: list[str]) -> str:
    """Guess who made the change from the file paths (decided by code, not a model)."""
    if any("android_checkin" in f for f in files):
        return "likely the check-in watchdog (check-in agent) writing to the main worktree while fixing coordinates / recording lessons"
    return "source unknown (a person or program edited tracked files on the runtime host)"


def dirty_watch(res: dict, prev: dict, push: Callable | None = None, now: float | None = None) -> dict:
    """Push one alert after >30 min of continuous dirtiness, only once; reset when clean. prev = last round's state; returns fields merged into this round's state."""
    now = now or time.time()
    if res.get("action") != "dirty":
        return {}                                       # clean -> reset (drop dirty_since)
    since = prev.get("dirty_since") or now
    out = {"dirty_since": since, "dirty_alerted": bool(prev.get("dirty_alerted"))}
    if not out["dirty_alerted"] and now - since >= DIRTY_ALERT_AFTER_S:
        files = [ln[3:].strip() if len(ln) > 3 else ln for ln in res.get("detail", [])]
        host = os.uname().nodename
        body = (f"{host} main worktree has been dirty for {int((now - since) / 60)} min; autosync is not pulling new code. "
                f"Files: {', '.join(files[:5])}. {_who(files)}. gideon-dev: commit into the repo, then restore.")
        try:
            if push is None:
                from .. import notifyclient
                push = notifyclient.push
            st = push("Runtime host code stalled: main worktree is dirty", body, "service.silent", f"autosync-dirty-{int(since)}")
            out["dirty_alerted"] = st in ("succeeded", "unknown")      # unknown is not resent either (prefer missing to duplicating)
        except Exception as e:  # a broken push never blocks autosync; retry next round
            out["dirty_alert_error"] = f"{type(e).__name__}: {e}"[:120]
    return out


def main() -> int:
    import fcntl
    STATE.parent.mkdir(parents=True, exist_ok=True)
    lock = (STATE.parent / "autosync.lock").open("w")
    try:                                    # cron and manual / RunAtLoad runs race for the git lock
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0
    res = autosync()
    try:
        prev = json.loads(STATE.read_text())
    except (OSError, ValueError):
        prev = {}
    res.update(dirty_watch(res, prev))
    STATE.write_text(json.dumps(res, ensure_ascii=False))
    if res["action"] not in ("none", "skip"):
        print(json.dumps(res, ensure_ascii=False))
    return 1 if res["action"] in ("error", "dirty") else 0
