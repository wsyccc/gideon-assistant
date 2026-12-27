# -*- coding: utf-8 -*-
"""Local owner / child-process locks for account-pool tickets (moved out of `poolpick`): who opened the ticket, is it alive, does a model child still hold it.

Used by `poolflow`'s orphan-ticket reclaim: only when the opener is dead and no model child holds the shared file lock is the ticket reported failed to the pool.
Purely local process checks: no pool access, no credentials; the caller supplies the lock directory (`<in-flight registry file>.workers`).
"""
from __future__ import annotations

import fcntl
import os
import re
from pathlib import Path
from typing import Any, Callable, Mapping

from ..hostid import machine_name as _machine_name


def boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return ""


def _parse_proc_stat(raw: str) -> tuple[str, int] | None:
    """Skip the parenthesized process name (may contain spaces or ")") and read state and start time."""
    end = raw.rfind(")")
    if end < 0:
        return None
    fields = raw[end + 1:].split()
    try:
        return fields[0], int(fields[19])
    except (IndexError, ValueError):
        return None


def _proc_stat_fields(pid: int) -> tuple[str, int] | None:
    raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    return _parse_proc_stat(raw)


def process_alive(owner: Mapping[str, Any], *, local_host: str | None = None,
                  local_boot: str | None = None, has_proc: bool | None = None) -> bool | None:
    """Liveness can only be confirmed on the same machine. Linux uses boot id and start time to detect reboot or PID reuse."""
    pid = owner.get("pid")
    if type(pid) is not int or pid <= 0 or pid > 2**31 - 1:
        return None
    if owner.get("host") != (_machine_name() if local_host is None else local_host):
        return None
    current_boot = boot_id() if local_boot is None else local_boot
    if owner.get("boot_id") and current_boot and owner["boot_id"] != current_boot:
        return False
    use_proc = Path("/proc/self/stat").is_file() if has_proc is None else has_proc
    if use_proc:
        try:
            stat = _proc_stat_fields(pid)
        except OSError:
            stat = None
        if stat is not None:
            state, start_ticks = stat
            recorded = owner.get("start_ticks")
            return state not in ("Z", "X", "x") and (recorded is None or recorded == start_ticks)
    # /proc is unavailable or hides this PID. Signal 0 only checks whether the process exists.
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return None
    return True


def ticket_owner(session_id: str) -> dict:
    pid = os.getpid()
    try:
        stat = _proc_stat_fields(pid)
    except OSError:
        stat = None
    return {"pid": pid, "host": _machine_name(), "boot_id": boot_id(),
            "start_ticks": stat[1] if stat else None,
            "worker_guard": True,
            "session_id": session_id or os.environ.get("GIDEON_DISPATCH_SESSION", "")}




def worker_dir(path: str) -> Path:
    return Path(f"{path}.workers")


def worker_path(ticket_id: str, path: str) -> Path:
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", ticket_id):
        raise ValueError("invalid pool ticket id")
    return worker_dir(path) / ticket_id


def run_with_ticket(ticket_id: str, run: Callable, argv: list[str], *, path: str, **kwargs):
    """The child inherits the lock. Even if the opener is killed, the ticket stays in use until the model exits."""
    worker = worker_path(ticket_id, path)
    worker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(worker, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return run(argv, pass_fds=(fd,), **kwargs)
    finally:
        os.close(fd)


def worker_state(worker: Path, *, remove: bool = False) -> tuple[bool, bool]:
    """Returns (launch attempted, may still be running). The record is removed only if the lock is obtained."""
    try:
        lease = worker.open("r+b")
    except FileNotFoundError:
        return False, False
    except OSError:
        return True, True
    with lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if remove:
                worker.unlink(missing_ok=True)
        except OSError:
            return True, True
    return True, False


