# -*- coding: utf-8 -*-
"""Mutex shared with dev-harness over the pm2 daemon (protocol defined by dev-harness; ⛔ do not import dev-harness's lib/pm2lock.py).

Protocol (implemented here from the file convention):
- Lock file `$PM2_HOME/dev-harness-mutate.lock` (default ~/.pm2; one lock per PM2_HOME).
- `os.open(path, O_RDWR|O_CREAT, 0o644)` → `fcntl.flock(fd, LOCK_EX|LOCK_NB)` polled until timeout; not acquired = skip this tick.
  The kernel releases the lock on process exit. Only flock decides ownership; the who/pid/since(epoch s)/host JSON in the file is informational (same shape; cleared before release).
- Not re-entrant across processes: nested use on the same thread reuses the held lock via a depth counter, ⛔ never a second fd (two fds in one process block each other);
  other threads in the same process queue on `_tlock` first, ⛔ never borrowing a lock held by another thread.
- Scope: every action that mutates the pm2 process table (start / restart / startOrReload / delete / save / resurrect / kill / update) runs under the lock;
  pure reads (jlist / ls / describe) do not. Gideon's only mutation point is `deploy._restart_pm2` (autosync code swap / restart-idle /
  dispatch self-heal deploy / deploy apply all go through it); swscan no longer touches pm2 / node (dev-harness upgrades those).
"""
from __future__ import annotations

import errno
import fcntl
import json
import os
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path

LOCK_NAME = "dev-harness-mutate.lock"
BUSY_TEXT = "pm2 is held by dev-harness"   # callers match this to mean "lock busy, skipped this tick" (≠ failure; retry next tick)
WAIT_S = 30.0                        # Gideon restarts take seconds; a dev-harness daemon swap may take minutes — if we can't get it, try next tick
_tlock = threading.RLock()           # threads in this process queue first (flock is per open file, so two fds in one process also block each other)
_local = threading.local()           # per-thread nesting depth: only same-thread nesting reuses the held lock


_BUSY_ERRNOS = {errno.EWOULDBLOCK, errno.EAGAIN}   # only these two mean "someone else holds it"


class LockError(OSError):
    """Lock file cannot be opened (permissions / read-only disk…) or flock fails with a non-"busy" error = persistent fault; ⛔ never retry silently as "busy". Callers report it as a failure."""


def lock_path() -> Path:
    home = os.environ.get("PM2_HOME") or os.path.expanduser("~/.pm2")
    return Path(home) / LOCK_NAME


@contextmanager
def mutate_lock(wait_s: float | None = None, poll_s: float = 1.0, *, why: str = "", sleep=time.sleep, clock=time.monotonic):
    """yield True = acquired (may mutate the pm2 process table inside the block); False = still busy after wait_s (default WAIT_S, read at call time) — ⛔ do not touch pm2 inside the block.
    Lock file cannot be opened / flock fails with anything other than EWOULDBLOCK → raises LockError."""
    wait_s = WAIT_S if wait_s is None else wait_s
    if getattr(_local, "depth", 0):  # this thread already holds it: reuse, no new fd
        _local.depth += 1
        try:
            yield True
        finally:
            _local.depth -= 1
        return
    end = clock() + wait_s
    if not _tlock.acquire(timeout=max(0.0, wait_s)):   # another thread in this process holds it (also mutating pm2); timeout = skip this tick
        yield False
        return
    try:
        p = lock_path()
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o644)
        except OSError as e:
            raise LockError(f"pm2 lock file {p} cannot be opened: {e}") from e
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as e:
                    if e.errno not in _BUSY_ERRNOS:   # ENOLCK / EBADF / EINVAL…: persistent fault, ⛔ never retry silently as busy
                        raise LockError(f"pm2 lock file {p} cannot be locked: {e}") from e
                    if clock() >= end:
                        yield False
                        return
                    sleep(poll_s)
            try:
                os.ftruncate(fd, 0)
                os.pwrite(fd, json.dumps({"who": f"gideon:{why}" if why else "gideon", "pid": os.getpid(),
                                          "since": time.time(),   # same shape as dev-harness (epoch s); it computes "held for N s" from this
                                          "host": socket.gethostname()}).encode(), 0)
            except OSError:
                pass                     # failing to write the info does not affect mutual exclusion (flock only)
            _local.depth = 1
            try:
                yield True
            finally:
                _local.depth = 0
                try:
                    os.ftruncate(fd, 0)      # clear the holder before releasing (as dev-harness does) so waiters never read a stale name
                except OSError:
                    pass
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    finally:
        _tlock.release()
