# -*- coding: utf-8 -*-
"""Staggering cron jobs: deploy computes minute / second by stable hash of the service id; never write minutes by hand.

Cause: 17 Gideon jobs cold-starting Python in the same minute at :00 / :30 on server (each plus a health stamp process), spiking the CPU.

The minute field of `schedule` in services.toml may only be:
- `H`    : once an hour (with the hour field, e.g. `H 4 * * *` = daily at some minute past 4, `H */6 * * *`, `H 17,18 * * *`);
- `H/N`  : every N minutes (N divides 60), offset in [0, N);
- `*`    : every minute (only seconds can be staggered).
Numeric minutes (`17,47`, `5-59/10`, `*/5`) = load_services rejects (`schedule_problem`).
For ordering (B must run m minutes after A) write `follows = "A"` + `follow_min = m`: B's offset = A's offset + m, not hashed separately.

Algorithm (`solve`, cron jobs of one machine only): each job gets a start offset from sha1(id); place from most to least frequent (ties by id),
trying candidate offsets from the start offset onward, picking the one that minimizes "peak jobs in one minute of the day on this machine after placing" (ties: total overlap with placed jobs, then closest to start);
error if the final peak > CAP (some frequencies must be lowered). Second: sha1(id + "/s") % SEC_SPREAD, `sleep S;` prefixed to the cron line (nothing for 0).
The same services.toml always gives the same result (deploy computes over **all** cron entries registered for the machine, including not-yet-installed only_dispatcher ones, so moving the dispatcher machine does not reshuffle);
adding / removing a job may move a batch of jobs (greedy on the global peak); if deploy apply lands between a daily job's old and new minute, it may be skipped or run twice that day.

`replay(crontab)`: expand a crontab (live `crontab -l` or a file) minute by minute, counting Gideon / all jobs started per minute;
`bin/gideon-dev deploy stagger` prints the before / after comparison (guide docs/dev/placement.md, staggering).
"""
from __future__ import annotations

import hashlib
import re
from collections import Counter
from dataclasses import dataclass

CAP = 4                 # max Gideon cron jobs starting in the same minute on one machine (acceptance condition)
SEC_SPREAD = 50         # second offset in [0, SEC_SPREAD): 10 s margin so sleep does not run into the next minute
DAY = 1440
_H = re.compile(r"^H(?:/(\d+))?$")


def _h(key: str) -> int:
    return int.from_bytes(hashlib.sha1(key.encode("utf-8")).digest()[:8], "big")


def _field(expr: str, lo: int, hi: int) -> set[int]:
    """Standard cron field → set of values (`*` `*/N` `a` `a-b` `a-b/N` `a/N` `a,b`); unrecognized → ValueError."""
    out: set[int] = set()
    for part in expr.split(","):
        m = re.fullmatch(r"(\*|\d+(?:-\d+)?)(?:/(\d+))?", part)
        if not m:
            raise ValueError(f"unrecognized cron field: {expr!r}")
        rng, step = m.group(1), int(m.group(2) or 1)
        if step <= 0:
            raise ValueError(f"cron step must be > 0: {expr!r}")
        if rng == "*":
            a, b = lo, hi
        elif "-" in rng:
            a, b = (int(x) for x in rng.split("-"))
        else:
            a = int(rng)
            b = hi if m.group(2) else a
        if not (lo <= a <= b <= hi):
            raise ValueError(f"cron field out of range: {expr!r}")
        out.update(range(a, b + 1, step))
    return out


def period_of(minute: str) -> int | None:
    """Minute field `H` → 60; `H/N` → N; `*` → 1; anything else (number / old style) → None."""
    if minute == "*":
        return 1
    m = _H.match(minute)
    if not m:
        return None
    return int(m.group(1)) if m.group(1) else 60


def schedule_problem(schedule: str) -> str:
    """Whether one services.toml cron schedule is valid → "" or the problem (load_services collects and reports)."""
    f = schedule.split()
    if len(f) != 5:
        return f"schedule needs 5 fields: {schedule!r}"
    n = period_of(f[0])
    if n is None:
        return (f"schedule minute field {f[0]!r} is hand-written: deploy staggers minutes by id hash, "
                f"write H (hourly) / H/N (every N minutes) / * (every minute), see docs/dev/placement.md")
    if n not in (1, 60) and (n < 2 or 60 % n):
        return f"schedule H/{n}: N must divide 60 (2, 3, 4, 5, 6, 10, 12, 15, 20, 30)"
    if n == 1 and f[1] != "*":
        return "schedule minute * is only for every minute (hour field also *)"
    try:
        _field(f[1], 0, 23)
    except ValueError as e:
        return f"schedule hour field: {e}"
    return ""


def follow_problem(lead_schedule: str, follower_schedule: str) -> str:
    """follows only works when both minute fields are H / H/N and hour is *: offset + follow_min wraps by period; with a fixed hour it wraps to the start of that hour = runs before the leader."""
    for name, sched in (("leader", lead_schedule), ("follower", follower_schedule)):
        f = sched.split()
        if len(f) != 5 or period_of(f[0]) in (None, 1) or f[1] != "*":
            return f"{name} schedule {sched!r} needs minute H / H/N and hour *"
    return ""


def fires(minute: str, hour: str) -> list[int]:
    """(expanded minute field, hour field) → minutes of the day it starts. Day / month / weekday ignored (conservative: runs every day)."""
    hs, ms = _field(hour, 0, 23), _field(minute, 0, 59)
    return sorted(h * 60 + m for h in hs for m in ms)


def minute_expr(offset: int, period: int) -> str:
    if period == 1:
        return "*"
    if period == 60:
        return str(offset)
    return f"{offset}-59/{period}"


@dataclass(frozen=True)
class Slot:
    minute: str        # expanded minute field (cron understands it)
    sec: int           # seconds to sleep before the cron line


def sec_of(sid: str) -> int:
    return _h(sid + "/s") % SEC_SPREAD


def _mh(job) -> tuple[str, str]:
    f = job.schedule.split()
    return f[0], f[1]


def solve(jobs: list, cap: int = CAP) -> dict[str, Slot]:
    """jobs: cron services of one machine (with id / schedule, optionally follows / follow_min) → {id: Slot}.
    Non-H minute fields (`*` every minute, standard forms in tests) keep their position but count toward load. Peak > cap → ValueError."""
    load = [0] * DAY
    out: dict[str, Slot] = {}
    by_id = {j.id: j for j in jobs}
    followers: dict[str, list] = {}
    for j in jobs:
        lead = getattr(j, "follows", "")
        if lead:
            if lead not in by_id or getattr(by_id[lead], "follows", ""):
                raise ValueError(f"{j.id}: follows {lead!r} must be a cron job on the same machine that follows nothing itself")
            if why := follow_problem(by_id[lead].schedule, j.schedule):
                raise ValueError(f"{j.id}: follows {lead!r}:{why}")
            followers.setdefault(lead, []).append(j)

    def follow_fires(lead_id: str, lead_off: int) -> list[tuple[str, str, list[int]]]:
        res = []
        for fj in followers.get(lead_id, []):
            fm, fh = _mh(fj)
            fn = period_of(fm) or 60
            expr = minute_expr((lead_off + int(getattr(fj, "follow_min", 0) or 0)) % fn, fn)
            res.append((fj.id, expr, fires(expr, fh)))
        return res

    free = [j for j in jobs if not getattr(j, "follows", "")]
    for j in (j for j in free if not _H.match(_mh(j)[0])):          # `*` every minute / standard forms: fixed position, place first
        m, hr = _mh(j)
        for t in fires(m, hr):
            load[t] += 1
        out[j.id] = Slot(m, sec_of(j.id))
    hashed = sorted((j for j in free if _H.match(_mh(j)[0])), key=lambda j: (period_of(_mh(j)[0]), j.id))
    for lead in hashed:
        m, hr = _mh(lead)
        n = period_of(m) or 60
        base = _h(lead.id) % n
        best = None
        for k in range(n):
            off = (base + k) % n
            ts = fires(minute_expr(off, n), hr)
            fl = follow_fires(lead.id, off)
            add = Counter(ts + [t for _, _, fts in fl for t in fts])     # a follower in the leader's minute adds +2
            score = (max(load[t] + c for t, c in add.items()), sum(load[t] * c for t, c in add.items()))   # compare peak first, then total overlap
            if best is None or score < best[0]:
                best = (score, off, ts, fl)
        _, off, ts, fl = best
        out[lead.id] = Slot(minute_expr(off, n), sec_of(lead.id))
        for fid, expr, fts in [(lead.id, "", ts)] + fl:
            for t in fts:
                load[t] += 1
            if expr:
                out[fid] = Slot(expr, sec_of(fid))
    if max(load, default=0) > cap:
        worst = max(range(DAY), key=lambda t: load[t])
        raise ValueError(f"after staggering one minute still has {load[worst]} jobs (cap {cap}, {worst // 60:02d}:{worst % 60:02d}): "
                         f"lower some frequencies, then deploy")
    return out


# ---------------- replay: how many a crontab starts per minute ----------------

@dataclass
class Replay:
    gideon: list[int]          # 1440 minutes a day, Gideon jobs started per minute
    total: list[int]           # all jobs (including dev-harness and others)

    def peak(self, which: str = "gideon") -> tuple[int, int]:
        arr = getattr(self, which)
        t = max(range(DAY), key=lambda i: arr[i])
        return arr[t], t

    def at(self, minute_of_hour: int, which: str = "gideon") -> int:
        """The largest of this minute across all hours (e.g. the :00 peak)."""
        arr = getattr(self, which)
        return max(arr[h * 60 + minute_of_hour] for h in range(24))

    def per_min_avg(self, which: str = "gideon") -> float:
        return sum(getattr(self, which)) / DAY


def replay(crontab: str) -> Replay:
    """crontab text → starts per minute. Env var lines / comments / @reboot skipped; unrecognized lines skipped (no crash)."""
    g, a = [0] * DAY, [0] * DAY
    for ln in crontab.splitlines():
        s = ln.strip()
        if not s or s.startswith("#") or s.startswith("@") or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", s):
            continue
        f = s.split(None, 5)
        if len(f) < 6:
            continue
        try:
            ts = fires(f[0], f[1])
        except ValueError:
            continue
        for t in ts:
            a[t] += 1
            if "# gideon:" in s:
                g[t] += 1
    return Replay(gideon=g, total=a)


def report(before: str, after: str) -> list[str]:
    """Before / after crontabs → human-readable comparison (printed by deploy stagger)."""
    out = []
    for name, r in (("before", replay(before)), ("after", replay(after))):
        pk, t = r.peak()
        out.append(f"{name}: peak {pk} Gideon jobs in one minute ({t // 60:02d}:{t % 60:02d}); max {r.at(0)} at :00, "
                   f"{r.at(30)} at :30; {r.per_min_avg():.2f} per minute on average; including other jobs, peak {r.peak('total')[0]}")
    return out
