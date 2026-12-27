# -*- coding: utf-8 -*-
"""Cross-machine single-flight lock for dispatch: a session-level advisory lock in the NAS gideon DB.

Why: the dispatch queue lives on server (a closed MacBook stops it), but `dispatch run` can also be started by hand on the
MacBook / Rusty; a local flock only covers one machine, so two machines dispatching at once would have two sessions fight
over the same items and rebase each other. The backlog's source of truth is already the gideon DB, so the lock lives
there too — no extra service.
- Acquire: start a **long-lived** psql (connection the same as the backlog's `backlogdb.pg_for`: server / rusty direct,
  MacBook via ssh), write `SELECT pg_try_advisory_lock(KEY);` to stdin, read back `t` = acquired; connection open = lock held.
- Release: close stdin (psql exits, the connection drops, PG releases automatically). A crashed process / a closed lid
  dropping ssh releases it the same way — no dead locks.
- Who holds it: the connection carries `PGAPPNAME=gideon-dispatch@<machine>`; when acquiring fails, pg_locks × pg_stat_activity reports the holder.
- DB unreachable: not acquired (fail closed, `DbLockError`); dispatch refuses with an explanation; never falls back to a local-only lock.
- Only in DB mode (`config/backlog.toml` store = "db"); file mode (tests / temp dirs) has no cross-machine lock, `for_root` returns None.
"""
from __future__ import annotations

import os
import select
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import backlogdb as BD

#: Advisory lock key (< 2^31: in pg_locks classid = 0, objid = KEY, objsubid = 1, which makes holder queries easy). Changing it = old and new versions don't exclude each other
KEY = 0x47494445                  # "GIDE"
APP_PREFIX = "gideon-dispatch@"
READ_TIMEOUT_S = 25


class DbLockError(RuntimeError):
    """DB unreachable / psql didn't answer as expected: the lock was not acquired (never treat it as acquired)."""


HOLDER_SQL = (f"SELECT coalesce(string_agg(a.application_name, ','), '') FROM pg_locks l "
              f"JOIN pg_stat_activity a ON a.pid = l.pid WHERE l.locktype = 'advisory' AND l.classid = 0 "
              f"AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database()) "   # advisory locks are per database
              f"AND l.objid = {KEY} AND l.objsubid = 1 AND l.granted;")


@dataclass
class DbLock:
    pg: BD.Pg                                     # argv / env come from pg_for (appname already set)
    key: int = KEY
    timeout: float = READ_TIMEOUT_S
    popen: Callable[..., subprocess.Popen] = subprocess.Popen     # injected by tests
    holder: str = ""                              # when not acquired: who holds it (application_name)
    _proc: subprocess.Popen | None = field(default=None, repr=False)

    def _readline(self, proc: subprocess.Popen) -> str:
        buf = b""
        deadline = time.monotonic() + self.timeout
        fd = proc.stdout.fileno()
        while not buf.endswith(b"\n"):
            left = deadline - time.monotonic()
            if left <= 0:
                raise DbLockError(f"psql didn't answer within {self.timeout:g}s")
            r, _, _ = select.select([fd], [], [], left)
            if not r:
                continue
            chunk = os.read(fd, 4096)
            if not chunk:                          # psql exited (unreachable / rejected)
                err = proc.stderr.read().decode(errors="replace").strip() if proc.stderr else ""
                raise DbLockError("psql exited: " + (err.splitlines()[0][:200] if err else f"rc={proc.wait()}"))
            buf += chunk
        return buf.decode(errors="replace").strip()

    def _ask(self, proc: subprocess.Popen, sql: str) -> str:
        proc.stdin.write((sql + "\n").encode())
        proc.stdin.flush()
        return self._readline(proc)

    def acquire(self) -> bool:
        """Acquired -> True (connection kept); held by someone else -> False (self.holder = who); unreachable -> DbLockError."""
        try:
            proc = self.popen(self.pg.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env=self.pg.env)
        except OSError as e:
            raise DbLockError(f"cannot start {self.pg.argv[0]}: {e}") from e
        try:
            got = self._ask(proc, f"SELECT pg_try_advisory_lock({int(self.key)});")
            if got == "t":
                self._proc = proc
                return True
            if got != "f":
                raise DbLockError(f"pg_try_advisory_lock returned something unexpected: {got[:80]}")
            self.holder = self._ask(proc, HOLDER_SQL) or "(holder not visible)"
            return False
        except OSError as e:                       # psql already exited while writing stdin (BrokenPipe): same as reading EOF, same message
            raise DbLockError(f"psql exited (pipe broken while writing: {e})") from e
        finally:
            if self._proc is not proc:
                self._close(proc)

    def alive(self) -> bool:
        """Is the lock still held: psql connection alive = held (if dropped, PG released it; don't assume you still hold it)."""
        return self._proc is not None and self._proc.poll() is None

    def release(self) -> None:
        if self._proc is not None:
            self._close(self._proc)
            self._proc = None

    @staticmethod
    def _close(proc: subprocess.Popen) -> None:
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()             # psql reads EOF and exits -> connection drops -> PG releases the session-level lock
            proc.wait(timeout=10)
        except (subprocess.TimeoutExpired, OSError):
            proc.kill()
            proc.wait()


def for_root(root: Path, host: str | None = None, popen=subprocess.Popen) -> DbLock | None:
    """DB mode -> the DbLock this machine should use; file mode -> None (no cross-machine lock). Machine without a registered transport -> BD.DbError."""
    conf = BD.load_conf(root)
    if conf is None:
        return None
    if host is None:
        from ..hostid import host_id
        host = host_id()
    return DbLock(BD.pg_for(conf, host, appname=APP_PREFIX + host), popen=popen)
