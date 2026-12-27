# -*- coding: utf-8 -*-
"""procread —— read a process's argv / env and walk the descendant closure by ppid (linux /proc, macOS sysctl); unreadable = None, never raises.
bl-ca444dc9 took over maintenance from dev-harness (a836e90a), criteria unchanged; manual: docs/design/claude-checks.md.
"""
from __future__ import annotations

import os
import struct
import sys
from typing import Dict, Iterable, List, Mapping, Optional, Tuple

__all__ = ["has_proc", "split_procargs2", "parse_procargs2", "env_pairs", "argv", "argv_env", "env", "env_entries",
           "pids_with_env_entry", "descendants", "DESCENDANTS_MAX"]

#: `sysctl` MIB: `{CTL_KERN, KERN_PROCARGS2, pid}` (macOS `<sys/sysctl.h>`).
_CTL_KERN = 1
_KERN_PROCARGS2 = 49
#: Max number of pids the descendant closure walks out (bounded; a whole local table is only a thousand or two).
DESCENDANTS_MAX = 100_000

_HAS_PROC: List[Optional[bool]] = [None]
_LIBC: list = []


# ── Pure functions ──────────────────────────────────────────────────────────────────
def _nul_items(raw: bytes) -> List[bytes]:
    """Raw bytes of `/proc/<pid>/{cmdline,environ}` → items (NUL separated; the empty string from the final NUL is dropped)."""
    parts = bytes(raw or b"").split(b"\0")
    if parts and parts[-1] == b"":
        parts = parts[:-1]
    return parts


def _decode(items: Iterable[bytes]) -> List[str]:
    return [it.decode("utf-8", "replace") for it in items]


def env_pairs(items: Iterable[bytes]) -> Dict[str, str]:
    """`[b"K=V", …]` → `{K: V}` (pure; items without `=` / with empty key are skipped; a later duplicate overrides)."""
    out: Dict[str, str] = {}
    for it in items or ():
        k, sep, v = bytes(it).partition(b"=")
        if sep and k:
            out[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
    return out


def split_procargs2(raw) -> Optional[Tuple[List[bytes], List[bytes]]]:
    """Raw bytes of macOS `sysctl KERN_PROCARGS2` → `(argv items, env items)` (pure, no decoding; wrong shape → None).

    Layout: `int argc` · exec_path · some `\\0` padding · argc argv entries (each `\\0` terminated) · env (each `\\0` terminated) · an empty string ·
    apple strings (`ptr_munge=` / `executable_file=` …, **not** env —— so stop at the first empty string).
    `argc < 0` / end of exec_path not found / fewer than argc argv entries (buffer truncated) → None (⛔ never treat half an argv as the exact argv)."""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) <= 4:
        return None
    argc = struct.unpack("i", bytes(raw[:4]))[0]
    rest = bytes(raw[4:])
    nul = rest.find(b"\0")
    if argc < 0 or nul < 0:
        return None
    parts = rest[nul:].lstrip(b"\0").split(b"\0")
    if len(parts) < argc:
        return None
    env_items = []
    for it in parts[argc:]:
        if not it:
            break
        env_items.append(it)
    return parts[:argc], env_items


def parse_procargs2(raw) -> Optional[Dict[str, object]]:
    """Raw bytes of `KERN_PROCARGS2` → `{"argv": [...], "env": {...}}` (pure; wrong shape → None)."""
    got = split_procargs2(raw)
    if got is None:
        return None
    return {"argv": _decode(got[0]), "env": env_pairs(got[1])}


def descendants(children: Mapping[int, Iterable[int]], roots: Iterable[int], *, limit: int = DESCENDANTS_MAX) -> set:
    """All descendants of `roots` from a "parent pid → child pid list" map (**excluding** roots) —— the **single** descendant closure
    (`killtree.descendants` / `pm2dupes.pm2_tree` both delegate to it). Bounded: each pid enters at most once (no spinning on cycles), total ≤ `limit`."""
    out: set = set()
    pending = [int(r) for r in roots or ()]
    seen = set(pending)
    while pending and len(out) < limit:
        for pid in children.get(pending.pop(), ()):
            if pid in seen:
                continue
            seen.add(pid)
            out.add(pid)
            pending.append(pid)
    return out


# ── IO ──────────────────────────────────────────────────────────────────────────────
def has_proc() -> bool:
    """Can this host read `/proc/<pid>/{cmdline,environ}` (linux yes; macOS has no `/proc`). Probed once by **capability** and cached."""
    if _HAS_PROC[0] is None:
        try:
            with open("/proc/self/environ", "rb"):
                _HAS_PROC[0] = True
        except OSError:
            _HAS_PROC[0] = False
    return bool(_HAS_PROC[0])


def _read_proc(pid, name: str) -> Optional[bytes]:
    try:
        with open("/proc/%d/%s" % (int(pid), name), "rb") as fh:
            return fh.read()
    except (OSError, ValueError, TypeError):
        return None


def _procargs2(pid) -> Optional[bytes]:
    """macOS: raw bytes of `KERN_PROCARGS2`; not macOS / unreadable (other user / exited) → None."""
    if sys.platform != "darwin":
        return None
    try:
        import ctypes  # —— hot path: pay for this import only when actually reading
        if not _LIBC:
            _LIBC.append(ctypes.CDLL(None, use_errno=True))
        libc = _LIBC[0]
        mib = (ctypes.c_int * 3)(_CTL_KERN, _KERN_PROCARGS2, int(pid))
        size = ctypes.c_size_t(0)
        if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or size.value <= 4:
            return None
        buf = ctypes.create_string_buffer(size.value)
        if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
            return None
        return buf.raw[:size.value]
    except Exception:  # —— unreadable = None, ⛔ do not let one process break the caller's whole verdict
        return None


def argv(pid) -> Optional[List[str]]:
    """Exact argv from the kernel; unreadable / empty (kernel thread / zombie) → None. Decodes only the argv half (hot path)."""
    if has_proc():
        raw = _read_proc(pid, "cmdline")
        return (_decode(_nul_items(raw)) or None) if raw is not None else None
    got = split_procargs2(_procargs2(pid))
    return (_decode(got[0]) or None) if got is not None else None


def argv_env(pid) -> Optional[Dict[str, object]]:
    """Exact argv + env → `{"argv": [...], "env": {...}}`; either one unreadable → None (on linux only same user / root can read environ)."""
    if has_proc():
        cmd, envb = _read_proc(pid, "cmdline"), _read_proc(pid, "environ")
        if cmd is None or envb is None:
            return None
        return {"argv": _decode(_nul_items(cmd)), "env": env_pairs(_nul_items(envb))}
    return parse_procargs2(_procargs2(pid))


def env_entries(pid) -> Optional[List[bytes]]:
    """Raw items of a process env (`b"K=V"`, undecoded; for "whole-entry literal match"). Unreadable → None."""
    if has_proc():
        raw = _read_proc(pid, "environ")
        return _nul_items(raw) if raw is not None else None
    got = split_procargs2(_procargs2(pid))
    return got[1] if got is not None else None


def env(pid) -> Optional[Dict[str, str]]:
    """Process env → `{K: V}`; unreadable → None (for macOS platform binaries argv is readable and env is `{}`)."""
    items = env_entries(pid)
    return env_pairs(items) if items is not None else None


def _all_pids() -> List[Tuple[int, Optional[int]]]:
    """All pids on the host (linux lists `/proc`, pgid not fetched now; macOS one `ps -axo pid=,pgid=`) → `[(pid, pgid | None)]`. Unreadable → []."""
    if has_proc():
        try:
            return [(int(n), None) for n in os.listdir("/proc") if n.isdigit()]
        except OSError:
            return []
    import subprocess
    try:
        res = subprocess.run(["ps", "-axo", "pid=,pgid="], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=3)
    except (OSError, subprocess.SubprocessError):
        return []
    out: List[Tuple[int, Optional[int]]] = []
    for ln in str(getattr(res, "stdout", "") or "").splitlines():
        try:
            pid, pgid = (int(x) for x in ln.split())
        except ValueError:
            continue
        out.append((pid, pgid))
    return out


def pids_with_env_entry(entry: str, *, self_pid: Optional[int] = None) -> Dict[int, int]:
    """Processes on the host whose env carries **this whole** `KEY=VALUE` (literal, whole entry) → `{pid: pgid}` (excluding `self_pid`, default this process).

    For `processtree` to "claim processes it started by env marker". Reads kernel env one by one, ⛔ no more `ps eww` split on whitespace: that way a process whose command-line **arguments**
    contain the marker (`grep <marker>`) would also count as carrying it. Cost: macOS one `ps` + one sysctl each (measured on a mac, 973 processes
    36ms; the old `ps eww` 64ms); linux reads each `/proc/<pid>/environ`, no fork.
    Blind spots same as `env`: macOS platform binaries (`/bin/sleep`), other users, and children with a wholly self-made env (`env -i`) are invisible."""
    needle = str(entry).encode("utf-8", "replace")
    me = os.getpid() if self_pid is None else int(self_pid)
    out: Dict[int, int] = {}
    for pid, pgid in _all_pids():
        if pid == me or pid <= 0:
            continue
        items = env_entries(pid)
        if not items or needle not in items:
            continue
        if pgid is None:
            try:
                pgid = os.getpgid(pid)
            except OSError:          # just exited → does not count
                continue
        out[pid] = pgid
    return out
