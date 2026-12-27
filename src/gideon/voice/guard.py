# -*- coding: utf-8 -*-
"""Run an engine subprocess under memory watch: check free memory before start, watch free / Swapouts / own memory / deadline, stop only the process group **we started**."""
from __future__ import annotations

import ctypes
import json
import os
import signal
import subprocess
import time
from pathlib import Path

from . import VoiceFail

TICK_S = 0.05
SWAP_EVERY_S = 0.5


class MacProbe:
    """macOS readings: system free percentage, cumulative swapped-out pages, a process's memory footprint (with peak)."""

    def __init__(self) -> None:
        self._lib = ctypes.CDLL("/usr/lib/libSystem.dylib")

    def free_pct(self) -> int:
        v, n = ctypes.c_int(), ctypes.c_size_t(4)
        if self._lib.sysctlbyname(b"kern.memorystatus_level", ctypes.byref(v), ctypes.byref(n), None, 0) != 0:
            raise VoiceFail("engine_error", "cannot read system free memory, not loading", "memory")
        return v.value

    def swapouts(self) -> int:
        try:                        # called synchronously in the watch loop: a hang counts as unreadable, do not stall the deadline and memory gates
            out = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, text=True, timeout=1).stdout
        except (OSError, subprocess.TimeoutExpired):
            raise VoiceFail("engine_error", "cannot read Swapouts", "memory") from None
        for line in out.splitlines():
            if line.startswith("Swapouts"):
                return int(line.split()[-1].rstrip("."))
        raise VoiceFail("engine_error", "cannot read Swapouts", "memory")

    def footprint_gb(self, pid: int) -> tuple[float, float]:
        """(current, peak) GB; process gone → (0, 0). rusage_info_v4: 16-byte uuid then 8 bytes per field, field 7 current, field 28 peak."""
        buf = (ctypes.c_uint64 * 64)()
        if self._lib.proc_pid_rusage(pid, 4, ctypes.byref(buf)) != 0:
            return 0.0, 0.0
        return buf[2 + 7] / 1e9, buf[2 + 28] / 1e9


def group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:      # macOS: also reported when only zombies are left in the group; wait and ask again
        return True
    return True


def stop_group(p: subprocess.Popen, grace_s: float = 1.0) -> bool:
    """Stop the process group we started and reap → whether anything is left."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if p.poll() is None or group_alive(p.pid):
            try:
                os.killpg(p.pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
        end = time.monotonic() + grace_s
        while time.monotonic() < end:
            if p.poll() is not None and not group_alive(p.pid):
                return False
            time.sleep(0.02)
    return p.poll() is None or group_alive(p.pid)


def ensure_free(probe, limits: dict, stage: str) -> int:
    free = probe.free_pct()
    if free < limits["min_free_pct"]:
        raise VoiceFail("low_memory", f"free memory {free}%, below {limits['min_free_pct']}%, model not loaded", stage)
    return free


def run_job(argv: list[str], job_dir: Path, stage: str, *, probe, limits: dict, deadline: float, env: dict,
            metrics: dict, clock=time.monotonic, keep_fds: tuple[int, ...] = ()) -> dict:
    """Run argv (output to job_dir) → last JSON line. Readings written to metrics[stage], also on failure. deadline is on the clock scale."""
    m = metrics.setdefault(stage, {})
    m["free_before_pct"] = low = ensure_free(probe, limits, stage)
    swap0, t0, next_swap, why, peak = probe.swapouts(), clock(), 0.0, None, 0.0
    if t0 >= deadline:
        raise VoiceFail("timeout", "already past the deadline at its turn, not started", stage)
    out, err = job_dir / f"{stage}.out", job_dir / f"{stage}.err"
    with out.open("wb") as fo, err.open("wb") as fe:
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=fo, stderr=fe, env=env, cwd=job_dir,
                             start_new_session=True, pass_fds=keep_fds)
    try:
        while p.poll() is None:
            now = clock()
            free, (cur, top) = probe.free_pct(), probe.footprint_gb(p.pid)
            low, peak = min(low, free), max(peak, cur, top)
            if now >= deadline:
                why = VoiceFail("timeout", f"not finished by the deadline (ran {now - t0:.1f} s)", stage)
            elif free < limits["kill_free_pct"]:
                why = VoiceFail("mem_guard", f"free memory fell to {free}%", stage)
            elif peak > limits["max_footprint_gb"]:          # system-recorded historical peak: a spike between samples counts too
                why = VoiceFail("mem_guard", f"process reached {peak:.1f}GB", stage)
            elif now - t0 >= next_swap:
                next_swap = now - t0 + SWAP_EVERY_S
                if (d := probe.swapouts() - swap0) > limits["max_swapout_pages"]:
                    why = VoiceFail("mem_guard", f"Swapouts grew by {d} pages", stage)
            if why:
                break
            time.sleep(TICK_S)
        if why is None and (d := probe.swapouts() - swap0) > limits["max_swapout_pages"]:      # growth between two looks counts too
            why = VoiceFail("mem_guard", f"Swapouts grew by {d} pages", stage)
        if why is None and clock() >= deadline:     # exited only after the deadline between two looks: result does not count either
            why = VoiceFail("timeout", f"finished only past the deadline (took {clock() - t0:.1f} s)", stage)
    finally:                     # normal exit, over limit, Ctrl-C, asked to end all come here: leave nothing behind
        left = stop_group(p)
        try:
            delta = probe.swapouts() - swap0
        except VoiceFail:                   # unreadable at wrap-up must not override an already decided timeout / limit
            delta = None
        m |= {"wall_s": round(clock() - t0, 2), "peak_gb": round(peak, 2), "min_free_pct": low,
              "swapouts_delta": delta, "rc": p.returncode, "leftover": left}
    if why:
        raise why
    if left or delta is None:
        raise VoiceFail("engine_error", "engine process group not fully cleared" if left else "cannot read Swapouts", stage)
    lines = out.read_text("utf-8", "replace").strip().splitlines()
    if p.returncode == 0 and lines:
        try:
            res = json.loads(lines[-1])
        except ValueError:
            res = None
        if isinstance(res, dict):
            return res
    tail = err.read_text("utf-8", "replace").strip().splitlines()[-1:] or [""]
    raise VoiceFail("engine_error", f"process exit code {p.returncode}: {tail[0][:200]}", stage)
