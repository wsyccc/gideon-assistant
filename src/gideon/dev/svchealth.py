# -*- coding: utf-8 -*-
"""Watchdog for "time since last success" of resident / scheduled services.

Motivation: the photo backup once failed every run for a month without anyone noticing. cron / launchd commands `stamp` after every run
(cron: deploy.cron_line via cronrun.py records it in the same process; launchd: launchd_plist appends
`bin/gideon-dev health stamp <id> $?` to the command; ⛔ services need no changes);
each runner's `service-health-<host>` runs `health check` on a timer: no success within max_silence → one Bark push to the owner
via executor notify.owner_push (one push per silent period; cleared after recovery, pushed again on the next silence).

Success criteria (`success` per service in services.toml; the logic lives only here):
- exit0      : exit code 0 counts as success (cron / launchd).
- pm2_online : the process is online in pm2 and runs the repo's script; check records a success every time it sees that (pm2).
- none       : not monitored (only manual / external, and success_note must say why).
State dir ~/.local/state/gideon/health/: `<id>.json` = last run / success; `_alerts.json` = first-seen time and already-pushed silent periods.

`check_boot` (run every round by `main_check`): reconciles boot autostart via `deploy.boot_status(host)` (will
pm2 / launchd services really come back after a reboot) — pushes Bark only on problems, using the hash of the problem set as request_id,
so the executor pushes once; pushes again only if the problems change or disappear and reappear; cleared on recovery. Unjudgeable (unreadable, ⛔ not the same as fine) is not pushed,
only printed; `_boot_alerts.json` holds its state separately (not mixed with the silence alerts in `_alerts.json`).
"""
from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

SUCCESS_KINDS = ("exit0", "pm2_online", "none")
SUCCESS_FOR_KIND = {"cron": ("exit0",), "launchd": ("exit0",), "pm2": ("pm2_online",),
                    "manual": ("none",), "external": ("none",)}
_DUR = re.compile(r"^(\d+)([mhd])$")
_UNIT = {"m": 60, "h": 3600, "d": 86400}


def state_dir() -> Path:
    """health/ under the Gideon state root (GIDEON_STATE_DIR → XDG → ~/.local/state/gideon, same as the receipt store)."""
    from ..agents.base import state_dir as root
    return root() / "health"


def parse_duration(s: str) -> int:
    """"30m" / "6h" / "2d" → seconds; bad format → ValueError."""
    m = _DUR.match((s or "").strip())
    if not m or int(m.group(1)) <= 0:
        raise ValueError(f"duration must be <positive int>m|h|d: {s!r}")
    return int(m.group(1)) * _UNIT[m.group(2)]


def cron_period_sec(schedule: str) -> int | None:
    """Recognizes only the common forms (`H/N * * * *`, `H * * * *`, `H 4 * * *`, `* * * * *`, and the old `*/N`, `M`, `M H`),
    otherwise None (no lower-bound check). H = the staggered minute deploy hashes from the id (stagger.py)."""
    f = schedule.split()
    if len(f) != 5 or f[2:] != ["*", "*", "*"]:
        return None
    mi, hr = f[0], f[1]
    if mi == "*" and hr == "*":
        return 60
    if mi.startswith("H"):
        mi = "*/" + mi[2:] if mi.startswith("H/") else "0"
    if hr == "*" and mi.startswith("*/") and mi[2:].isdigit():
        return int(mi[2:]) * 60
    if hr == "*" and mi.isdigit():
        return 3600
    if mi.isdigit() and hr.isdigit():
        return 86400
    return None


def validate(sv) -> list[str]:
    """Is a service's monitoring declaration valid → list of problems (aggregated by deploy.load_services)."""
    errs = []
    if sv.success not in SUCCESS_KINDS:
        return [f"{sv.id}: success must declare a success criterion, one of {SUCCESS_KINDS}"]
    if sv.success not in SUCCESS_FOR_KIND.get(sv.kind, ()):
        errs.append(f"{sv.id}: success for kind={sv.kind} must be one of {SUCCESS_FOR_KIND.get(sv.kind)}")
    if sv.success == "none":
        if not sv.success_note:
            errs.append(f"{sv.id}: success = none requires success_note (why it is not monitored)")
        return errs
    try:
        sec = parse_duration(sv.max_silence)
    except ValueError as e:
        return errs + [f"{sv.id}: max_silence {e}"]
    period = sv.interval_sec if sv.kind == "launchd" else cron_period_sec(sv.schedule) if sv.kind == "cron" else None
    if period and sec < 2 * period:
        errs.append(f"{sv.id}: max_silence {sv.max_silence} must cover at least two periods ({2 * period // 60}m), otherwise a single failure triggers a false alarm")
    return errs


# ---------------- stamp: record after every run ----------------

def _read(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _write(p: Path, data: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def stamp(sid: str, rc: int, *, now: float | None = None, d: Path | None = None) -> dict:
    """Record one run; rc == 0 also records a success. On non-zero rc last_ok is unchanged."""
    if not re.match(r"^[a-z0-9][a-z0-9-]*$", sid):
        raise ValueError(f"invalid service id: {sid!r}")
    t = time.time() if now is None else now
    p = (d or state_dir()) / f"{sid}.json"
    rec = _read(p)
    rec.update(id=sid, last_run=t, last_rc=int(rc))
    if rc == 0:
        rec["last_ok"] = t
        rec["fails_since_ok"] = 0
    else:
        rec["fails_since_ok"] = int(rec.get("fails_since_ok") or 0) + 1
    _write(p, rec)
    return rec


# ---------------- check: who has been silent too long ----------------

@dataclass
class Status:
    id: str
    title: str
    max_silence: int
    since: float                 # silence counted from max(last success, first monitored)
    last_ok: float | None
    last_rc: int | None
    fails: int
    overdue: bool

    def line(self, now: float) -> str:
        ok = f"last success {_human(now - self.last_ok)} ago" if self.last_ok else "no success since monitoring began"
        tail = f", {self.fails} failures since (latest rc={self.last_rc})" if self.fails else ""
        return f"{self.id}: {ok}{tail}; silent {_human(now - self.since)} / limit {_human(self.max_silence)}"


def _human(sec: float) -> str:
    sec = max(0, int(sec))
    if sec >= 86400:
        return f"{sec / 86400:.1f} d"
    if sec >= 3600:
        return f"{sec / 3600:.1f} h"
    return f"{sec // 60} min"


def evaluate(services, *, now: float, d: Path, pm2_ok: Callable[[object], bool] | None = None) -> list[Status]:
    """Only the services passed in (callers filter by host). pm2_online is judged live via pm2_ok(sv) and recorded every round."""
    alerts = _read(d / "_alerts.json")
    first = alerts.setdefault("first_seen", {})
    out = []
    for sv in services:
        if sv.success == "none":
            continue
        if sv.success == "pm2_online" and pm2_ok is not None:
            stamp(sv.id, 0 if pm2_ok(sv) else 1, now=now, d=d)
        first.setdefault(sv.id, now)
        rec = _read(d / f"{sv.id}.json")
        last_ok = rec.get("last_ok")
        since = max(float(last_ok or 0), float(first[sv.id]))
        lim = parse_duration(sv.max_silence)
        out.append(Status(sv.id, sv.title, lim, since, last_ok, rec.get("last_rc"),
                          int(rec.get("fails_since_ok") or 0), now - since > lim))
    _write(d / "_alerts.json", alerts)
    return out


def alert_request_id(host: str, st: Status) -> str:
    """Same silent period (unchanged since) = same request_id: the executor guarantees a single push even if the state file is lost."""
    return f"svc-silence-{host}-{st.id}-{int(st.since)}"


def check(services, host: str, *, now: float | None = None, d: Path | None = None,
          pm2_ok: Callable | None = None, push: Callable[[str, str, str], str] | None = None,
          dry_run: bool = False) -> tuple[list[Status], list[str]]:
    """→ (per-service status, actions this round). push(title, body, request_id) → executor result status (succeeded / failed / unknown / ...).

    Push failed / rejected (not accepted) → not recorded, retried next round; succeeded / unknown → this silent period is recorded as pushed
    (unknown is not re-pushed: ⛔ never rerun on an unclear result). Recovery → record cleared.
    """
    t = time.time() if now is None else now
    d = d or state_dir()
    sts = evaluate(services, now=t, d=d, pm2_ok=pm2_ok)
    alerts = _read(d / "_alerts.json")
    sent = alerts.setdefault("alerted", {})
    acts = []
    for st in sts:
        key = str(int(st.since))
        if not st.overdue:
            if sent.pop(st.id, None) is not None:
                acts.append(f"{st.id}: recovered, alert record cleared")
            continue
        if sent.get(st.id, {}).get("since") == key:
            continue
        title = f"Gideon service silent: {st.id} ({host})"
        body = f"{st.title}\n{st.line(t)}\nCheck: ssh to {host} and read the logs; bin/gideon-dev health check"
        if dry_run:
            acts.append(f"{st.id}: overdue, would push (dry-run, not sent)")
            continue
        res = push(title, body, alert_request_id(host, st)) if push else "failed"
        if res in ("succeeded", "unknown"):
            sent[st.id] = {"since": key, "at": t, "result": res}
        acts.append(f"{st.id}: overdue, push {res}")
    if not dry_run:
        _write(d / "_alerts.json", alerts)
    return sts, acts


# ---------------- check_boot: boot autostart reconciliation, Bark on failure ----------------

def boot_alert_request_id(host: str, probs: list[str]) -> str:
    """Same problem set (unchanged content) uses the same request_id so the executor pushes once; changed / disappeared-then-reappeared → new id."""
    h = hashlib.sha256("\n".join(sorted(probs)).encode("utf-8")).hexdigest()[:16]
    return f"boot-audit-{host}-{h}"


def check_boot(host: str, *, d: Path | None = None, push: Callable[[str, str, str], str] | None = None,
               dry_run: bool = False, status: tuple[list[str], list[str]] | None = None) -> tuple[list[str], list[str]]:
    """→ (problems, unjudgeable). Push only on problems (once per problem set; dry_run looks without pushing or recording). Unjudgeable is not a problem and is not pushed.
    status: injected by tests; None = call `deploy.boot_status(host)` live."""
    if status is None:
        from . import deploy as D
        status = D.boot_status(host)
    probs, unjudge = status
    d = d or state_dir()
    state = _read(d / "_boot_alerts.json")
    if not probs:
        if state.pop(host, None) is not None:
            _write(d / "_boot_alerts.json", state)
        return probs, unjudge
    rid = boot_alert_request_id(host, probs)
    if dry_run or state.get(host) == rid:
        return probs, unjudge
    title = f"Gideon boot autostart check failed: {host}"
    body = "\n".join(probs) + "\nCheck: bin/gideon-dev deploy check"
    res = (push or executor_push)(title, body, rid)
    if res in ("succeeded", "unknown"):
        state[host] = rid
        _write(d / "_boot_alerts.json", state)
    return probs, unjudge


# ---------------- Sustained high temperature: push once only when any machine's CPU / GPU stays > 100°C ----------------

TEMP_LIMIT_C = 100.0
TEMP_SUSTAIN_SEC = 15 * 60
TEMP_FIELDS = (("cpu_temp_c", "CPU"), ("gpu_temp_c", "GPU"))


def temp_alert_request_id(host: str, sensor: str, since: float) -> str:
    return f"temp-hot-{host}-{sensor}-{int(since)}"


AI_USAGE_ENV = "~/services/ai_usage/.env"
AI_USAGE_SECRET_ENV = "~/.config/gideon/ai-usage.env"


def _read_env_file(path: str) -> dict:
    out: dict = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            out[k.strip()] = v
    return out


def fetch_host_metrics(*, urlopen=None, env_path: str | None = None) -> dict:
    """hosts from the local exporter's /status on server; raises OSError / ValueError if unreadable (callers treat it as unjudgeable)."""
    import urllib.request

    if env_path:
        e = _read_env_file(env_path)
    else:
        # token source of truth = the 600-mode cache of the secret table `ai-usage.env` (read last, wins); port etc. come from the run dir .env
        e = {}
        # same override variable as the exporter, so both read the same cache
        for p in (AI_USAGE_ENV, os.environ.get("AI_USAGE_SECRET_ENV") or AI_USAGE_SECRET_ENV):
            try:
                e.update(_read_env_file(os.path.expanduser(p)))
            except OSError:
                pass
    token, port = e.get("AI_USAGE_TOKEN", ""), e.get("AI_USAGE_PORT", "8765")
    if not token:
        raise ValueError("exporter .env has no AI_USAGE_TOKEN")
    req = urllib.request.Request(f"http://127.0.0.1:{port}/status", headers={"Authorization": f"Bearer {token}"})
    with (urlopen or urllib.request.urlopen)(req, timeout=10) as r:
        return json.load(r).get("hosts") or {}


def check_temps(hosts: dict, *, now: float, d: Path | None = None,
                push: Callable[[str, str, str], str] | None = None, dry_run: bool = False) -> list[str]:
    """hosts = hosts from the exporter's /status. A sensor > threshold for ≥ 15 consecutive minutes → push once; dropping below resets (pushes again if it heats up again).
    Unreadable (null / host offline) = unjudgeable: no push and its timer is untouched. → status lines."""
    d = d or state_dir()
    state = _read(d / "_temps.json")
    lines: list[str] = []
    for host, m in sorted(hosts.items()):
        if not isinstance(m, dict):
            continue
        for field, label in TEMP_FIELDS:
            key = f"{host}.{field}"
            v = m.get(field)
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                continue
            rec = state.get(key) or {}
            if v <= TEMP_LIMIT_C:
                state.pop(key, None)
                continue
            rec.setdefault("since", now)
            lines.append(f"{host} {label} {v:g}°C > {TEMP_LIMIT_C:g}°C for {_human(now - rec['since'])}")
            if now - rec["since"] >= TEMP_SUSTAIN_SEC and not rec.get("alerted") and not dry_run:
                res = (push or functools.partial(executor_push, category="host.overheat"))(
                    f"{host} {label} sustained high temperature",
                    f"{label} {v:g}°C, above {TEMP_LIMIT_C:g}°C for {_human(now - rec['since'])}",
                    temp_alert_request_id(host, field, rec["since"]))
                if res in ("succeeded", "unknown"):
                    rec["alerted"] = True
            state[key] = rec
    if not dry_run:
        _write(d / "_temps.json", state)
    return lines


def executor_push(title: str, body: str, request_id: str, category: str = "service.silent") -> str:
    """Calls notify.owner_push through the executor (with request_id; receipt is queryable)."""
    from .. import notifyclient
    return notifyclient.push(title, body, category, request_id)


def main_check(host: str, *, dry_run: bool = False) -> int:
    from .. import config as C
    from . import deploy as D
    mine = D.installed_here(D.load_services(C.REPO_ROOT), host)
    jl: list | None = None

    def pm2_ok(sv) -> bool:
        nonlocal jl
        if jl is None:
            jl = D._pm2_jlist()
        return D.pm2_status(sv, C.REPO_ROOT, jl) == ""

    t = time.time()
    sts, acts = check(mine, host, now=t, pm2_ok=pm2_ok, push=executor_push, dry_run=dry_run)
    for st in sts:
        print(("⛔ " if st.overdue else "✓ ") + st.line(t))
    for a in acts:
        print("  → " + a)
    probs, unjudge = check_boot(host, push=executor_push, dry_run=dry_run)
    for p in probs:
        print("⛔ boot autostart: " + p)
    for u in unjudge:
        print("❓ boot autostart unjudgeable: " + u)
    try:
        for line in check_temps(fetch_host_metrics(), now=t, push=executor_push, dry_run=dry_run):
            print("🌡 " + line)
    except (OSError, ValueError) as exc:
        print(f"❓ temperature unjudgeable: {type(exc).__name__}")
    return 0          # 0 even when something is overdue: this command is itself monitored (exit0); overdue ≠ the watchdog itself is broken
