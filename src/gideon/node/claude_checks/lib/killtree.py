# -*- coding: utf-8 -*-
"""killtree: reap a whole process tree + the process groups it leads (TERM → grace → KILL).

Usage: killtree [--dry-run] <pid>…

Taken over from dev-harness, rule unchanged; manual docs/design/claude-checks.md.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from typing import Callable, Iterable, NamedTuple, Optional


class Row(NamedTuple):
    pid: int
    ppid: int
    pgid: int
    age_s: int        # -1 = etime unparseable
    rss_kb: int       # -1 = unreadable
    stat: str         # `ps -o stat=`; `Z…` = zombie (already dead, just not reaped by its parent yet)
    command: str


#: Columns of one full-table snapshot. `command=` must be last (it has spaces); `-ww` is required (else truncated to terminal width).
PS_COLUMNS = "pid=,ppid=,pgid=,etime=,rss=,stat=,command="
#: Upper bound (seconds) of a full-table `ps`. Calls from a gate pass a shorter one (a gate must not stall Bash).
PS_TIMEOUT_S = 10.0
#: Wait after TERM before KILL.
TERM_GRACE_S = 3.0
#: Max rounds of "TERM → snapshot again → take in newly appeared group members" (runners spawn workers while being killed).
MAX_PASSES = 3

_LIB = os.path.dirname(os.path.realpath(__file__))
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)
import procread  # the only copy of the descendant closure


def _parse_etime(raw):
    """Elapsed time of `ps -o etime=` in seconds; None if unparseable."""
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not value:
        return None
    days = 0
    if "-" in value:
        day_text, _, value = value.partition("-")
        if not day_text.isdigit():
            return None
        days = int(day_text)
    parts = value.split(":")
    if not 1 <= len(parts) <= 3 or not all(part.isdigit() for part in parts):
        return None
    values = [int(part) for part in parts]
    while len(values) < 3:
        values.insert(0, 0)
    hours, minutes, seconds = values
    return float(days * 86400 + hours * 3600 + minutes * 60 + seconds)


def _age_s(value: str) -> int:
    """`[[DD-]HH:]MM:SS` → seconds; unparseable → -1 (⛔ never fall back to 0: 0 s reads as "just started")."""
    got = _parse_etime(value)
    return -1 if got is None else int(got)


def parse_ps(stdout: str) -> dict:
    """Output of `ps -ww -Ao <PS_COLUMNS>` → `{pid: Row}`. Unparseable lines are skipped (no raise)."""
    table: dict = {}
    for line in (stdout or "").splitlines():
        parts = line.strip().split(None, 6)
        if len(parts) < 6:
            continue
        try:
            pid, ppid, pgid = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        try:
            rss = int(parts[4])
        except ValueError:
            rss = -1
        command = parts[6] if len(parts) > 6 else ""
        table[pid] = Row(pid, ppid, pgid, _age_s(parts[3]), rss, parts[5], command)
    return table


def snapshot(timeout_s: float = PS_TIMEOUT_S) -> Optional[dict]:
    """Machine-wide process snapshot `{pid: Row}`; unreadable (no ps / timeout / non-zero exit / empty) → **None** (= can't tell).

    `ps` is resolved via PATH (⛔ don't hardcode `/bin/ps`): tests inject a fake `ps` via PATH to seal verdicts
    (same as `tests/procworld.py`); in production the PATH of Claude Code / pm2 has `/bin`.
    """
    ps = shutil.which("ps")
    if not ps:
        return None
    try:
        res = subprocess.run([ps, "-ww", "-Ao", PS_COLUMNS], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=timeout_s, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    return parse_ps(res.stdout) or None


def alive(table: dict, pid: int) -> bool:
    """In the snapshot and not a zombie."""
    row = table.get(pid)
    return row is not None and not row.stat.startswith("Z")


def children_map(table: dict) -> dict:
    kids: dict = {}
    for row in table.values():
        kids.setdefault(row.ppid, []).append(row.pid)
    return kids


def descendants(table: dict, roots: Iterable[int]) -> set:
    """All descendants of `roots` (**excluding** roots), walking ppid, bounded. The closure has one copy: `procread.descendants`."""
    return procread.descendants(children_map(table), roots)


def lineage(table: dict, pid: int) -> set:
    """`pid` itself + its ancestor chain (bounded)."""
    out = {int(pid)}
    cur = int(pid)
    for _ in range(256):
        row = table.get(cur)
        if row is None or row.ppid in out or row.ppid <= 0:
            break
        out.add(row.ppid)
        cur = row.ppid
    return out


def tree_members(table: dict, roots: Iterable[int], *, follow_groups: bool = True) -> set:
    """All pids `killtree <roots>` would reap (**the only copy**; gates asking "what does this killtree touch" call it too).

    = roots (still alive) ∪ their descendants ∪ all members of **process groups led by these** ∪ those members' descendants.
    "Leads" = `pgid == pid`; the roots' own numbers also count as group ids (leader dead, members alive:
    after the main process is killed, workers are adopted by launchd, the ppid link breaks, the group id stays).
    ⚠ Group ids aren't reused: POSIX never gives the leader's pid to a new process while the group has members.
    pid 0 / 1 never enter. `follow_groups=False` → only roots ∪ their ppid descendants (see the header).
    """
    roots = {int(r) for r in roots if int(r) > 1}
    members = {r for r in roots if r in table}
    members |= descendants(table, members)
    if follow_groups:
        groups = {p for p in members if table[p].pgid == p} | roots
        members |= {p for p, row in table.items() if row.pgid in groups}
        members |= descendants(table, members)
    members.discard(0)
    members.discard(1)
    return members


class Plan(NamedTuple):
    targets: tuple         # pids to reap (sorted)
    refused: tuple         # refused roots (self / own ancestors / ≤1)
    missing: tuple         # roots not in the snapshot (already gone)


def plan(table: dict, roots: Iterable[int], *, self_pid: int, follow_groups: bool = True) -> Plan:
    """Pure: given a snapshot and roots, compute what to reap and what to refuse. Never touches `self_pid`'s ancestor chain."""
    roots = [int(r) for r in roots]
    mine = lineage(table, self_pid)
    refused = tuple(sorted({r for r in roots if r <= 1 or r in mine}))
    usable = [r for r in roots if r not in refused]
    missing = tuple(sorted({r for r in usable if r not in table}))
    targets = tree_members(table, usable, follow_groups=follow_groups) - mine
    return Plan(tuple(sorted(targets)), refused, missing)


def _signal(pid: int, sig: int, killer: Callable) -> str:
    try:
        killer(pid, sig)
        return "sent"
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        return "eperm"
    except OSError as e:
        return "error:%s" % (e.strerror or e)


def kill_tree(roots: Iterable[int], *, grace_s: float = TERM_GRACE_S, dry_run: bool = False,
              snap: Callable = snapshot, killer: Callable = os.kill,
              sleep: Callable = time.sleep, self_pid: Optional[int] = None, follow_groups: bool = True) -> dict:
    """Reap the whole tree of `roots`. Returns `{rc, targets, refused, missing, survivors, rows, note}`.
    `follow_groups=False`: don't absorb by process group (initially and during grace only ppid descendants; see the header).

    All IO is injectable (`snap` / `killer` / `sleep`); the rules are in `plan()` / `tree_members()`.
    """
    roots = [int(r) for r in roots]
    self_pid = os.getpid() if self_pid is None else int(self_pid)
    table = snap()
    if table is None:
        return {"rc": 3, "targets": [], "refused": [], "missing": [], "survivors": [], "rows": [],
                "note": "cannot read the process table (no ps / timeout): no signal sent"}
    p = plan(table, roots, self_pid=self_pid, follow_groups=follow_groups)
    rows = [table[t] for t in p.targets if t in table]
    out = {"rc": 0, "targets": list(p.targets), "refused": list(p.refused),
           "missing": list(p.missing), "survivors": [], "rows": rows, "note": ""}
    if p.refused:
        out["rc"] = 2
        out["note"] = "refused: %s is self or an own ancestor (or pid ≤ 1): killtree never reaps its own chain" % (
            ", ".join(map(str, p.refused)))
        return out
    if dry_run or not p.targets:
        if not p.targets:
            out["note"] = "no process to reap (%s are all gone)" % ", ".join(map(str, roots))
        return out
    signalled: set = set()
    groups = ({r for r in roots} | {t for t in p.targets if table[t].pgid == t}) if follow_groups else set()
    targets = set(p.targets)
    #: How each target looked when first seen: used to verify identity before the second signal (KILL): if a pid died during
    #: the grace and went to another process, its pgid differs / it is younger than before ⇒ not ours, leave it.
    known = {t: table[t] for t in targets}
    unreadable = [0]          # times `ps` was unreadable during grace / recheck

    def ours(tbl: dict, pid: int) -> bool:
        row, was = tbl.get(pid), known.get(pid)
        if row is None or was is None or row.stat.startswith("Z") or row.pgid != was.pgid:
            return False
        return was.age_s < 0 or row.age_s < 0 or row.age_s >= was.age_s

    def fresh_snap():
        """⛔ Unreadable ≠ all gone: return None, the caller treats it as "unknown this beat", never an empty table."""
        got = snap()
        if got is None:
            unreadable[0] += 1
        return got

    def wait_gone(pids: set, budget: float):
        """Wait for `pids` to be gone; returns the last snapshot **actually read** (never read → None)."""
        deadline = time.monotonic() + max(0.0, budget)
        last = None
        while True:
            got = fresh_snap()
            if got is not None:
                last = got
                if not any(ours(got, pid) for pid in pids):
                    return last
            if time.monotonic() >= deadline:
                return last
            sleep(0.1)

    def term(pids):
        for pid in sorted(pids):
            _signal(pid, signal.SIGTERM, killer)
            signalled.add(pid)

    term(targets)
    for _ in range(MAX_PASSES):
        table = wait_gone(signalled, grace_s)
        if table is None:
            break
        mine = lineage(table, self_pid)
        live = {pid for pid in signalled if ours(table, pid)}
        # newly appeared meanwhile: descendants of the collected set still alive + group members (workers spawned before the runner died).
        # ⚠ absorb by group only groups that still hold a live member we saw: once all are dead the leader's number can go to an
        #   **unrelated new leader** (every Bash call's outer zsh is one): that group isn't ours.
        live_groups = groups & {known[pid].pgid for pid in live}
        fresh = (descendants(table, live) | {q for q, row in table.items() if row.pgid in live_groups}) - mine
        fresh = {q for q in fresh if alive(table, q) and q > 1} - signalled
        if not fresh:
            break
        known.update({q: table[q] for q in fresh})
        targets |= fresh
        term(fresh)                       # ⛔ signal as soon as found, not next round (ones found in the last round once got no signal)
    out["targets"] = sorted(targets)
    out["rows"] = [known[t] for t in sorted(targets)]
    table = wait_gone(signalled, 0.0) if signalled else {}
    if table is None:
        out["rc"] = 3
        out["survivors"] = sorted(signalled)
        out["note"] = ("TERM sent to %d processes, then the process table stayed unreadable (ps timeout / failed %d times): **can't tell** "
                       "whether they're gone, KILL not sent (identity unverifiable). Rerun `killtree %s` later." % (
                           len(signalled), unreadable[0], " ".join(map(str, roots))))
        return out
    left = sorted(pid for pid in signalled if ours(table, pid))
    for pid in left:
        _signal(pid, signal.SIGKILL, killer)
    if left:
        table = wait_gone(set(left), max(1.0, grace_s))
        if table is None:
            out["rc"] = 3
            out["survivors"] = left
            out["note"] = "process table unreadable after KILL: can't tell whether these are gone: %s" % ", ".join(map(str, left))
            return out
        left = sorted(pid for pid in left if ours(table, pid))
    out["survivors"] = left
    if left:
        out["rc"] = 3
        out["note"] = "still alive after TERM + KILL: %s (check `ps -o pid,stat,user,command -p <pid>`: D/U state / another user?)" % (
            ", ".join(map(str, left)))
    return out


def _fmt_row(row: Row) -> str:
    mb = "%.0fMB" % (row.rss_kb / 1024.0) if row.rss_kb >= 0 else "?MB"
    return "  pid=%d ppid=%d pgid=%d rss=%s  %s" % (row.pid, row.ppid, row.pgid, mb, row.command[:160])


class _Parser(argparse.ArgumentParser):
    """Usage error → rc 1 (argparse defaults to 2, colliding with "refused: self / own ancestor")."""

    def error(self, message):
        self.print_usage(sys.stderr)
        sys.stderr.write("killtree: %s\n" % message)
        raise SystemExit(1)


def main(argv=None) -> int:
    ap = _Parser(
        prog="killtree",
        description="Reaping a process = reaping its whole tree + the process groups it leads (TERM → grace → KILL).")
    ap.add_argument("pids", nargs="+", help="root pid(s)")
    ap.add_argument("--dry-run", action="store_true", help="only list what would be reaped, send no signal")
    ap.add_argument("--grace", type=float, default=TERM_GRACE_S, help="seconds to wait after TERM before KILL")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args(argv)
    try:
        roots = [int(x) for x in args.pids]
    except ValueError:
        ap.error("pid must be an integer (to find processes by name: run `LC_ALL=C pgrep -fl <substring>` first, then pass the pid)")
        return 1
    res = kill_tree(roots, grace_s=args.grace, dry_run=args.dry_run)
    if args.json:
        res = dict(res, rows=[r._asdict() for r in res["rows"]])
        print(json.dumps(res, ensure_ascii=False))
        return int(res["rc"])
    verb = "would reap" if args.dry_run else "reaping"
    print("killtree %s → %s %d processes%s" % (" ".join(map(str, roots)), verb, len(res["targets"]),
                                        " (dry-run, no signal sent)" if args.dry_run else ""))
    for row in res["rows"]:
        print(_fmt_row(row))
    if res["note"]:
        print(res["note"], file=sys.stderr if res["rc"] else sys.stdout)
    if not args.dry_run and res["rc"] == 0 and res["targets"]:
        print("all exited")
    return int(res["rc"])


if __name__ == "__main__":
    raise SystemExit(main())
