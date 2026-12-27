# -*- coding: utf-8 -*-
"""Flow graph of the fseventsd guard on friday (manual docs/design/fsevents-guard.md, graph block `<!-- flowgraph:fsevents-guard -->`).

One beat (launchd, every 120 s) = read the process → consecutive-over check → count / cooldown / grant gates → restart → read back → settle → send alerts → daily digest.
Only three side effects, one node each: `restart` (sudo killall, claim recorded first), `flush` (DM Alex the alerts queued in state), `digest` (daily).
Process dies after `restart`: the next beat sees the unsettled claim → just reads back, ⛔ no second killall (`safety.write-needs-readback`).
Alerts are queued in state (`pending`) before sending: send failure / death midway → the next beat sends (new request_id, ⛔ never reused: the executor would replay the failed receipt).
"""
# Chinese by design: alert detail sentences (read-back and gate reasons) are pushed to Alex.
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypedDict

from ..adapters import flowgraph as FG
from . import fsevents as F

Push = Callable[[str, str, str, str], str]       # push(title, body, category, request_id) -> status
SENT = ("succeeded", "unknown")                  # counts as sent: unknown = may have arrived, ⛔ no resend; others (failed / rejected / …) retry next beat


def default_run(argv, timeout: float = 30):
    try:
        p = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return -1, "", "timeout"
    except OSError as e:
        return -2, "", str(e)
    return p.returncode, p.stdout, p.stderr


def default_push(title: str, body: str, category: str, request_id: str) -> str:
    from .. import notifyclient
    return notifyclient.push(title, body, category, request_id)


@dataclass
class Env:
    conf: F.Conf
    store: F.Store
    run: F.Run = default_run
    now: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    push: Push = default_push
    drill: bool = False


class S(TypedDict, total=False):
    proc: dict | None
    read_error: str
    over_n: int
    alert: str            # which alert to queue (empty = none)
    detail: str           # reason sentence in the alert
    alert_key: str        # dedup key (same key already sent / queued = not queued again)
    alert_status: str
    restart: str          # sent / refused
    kill_rc: int
    rb: str               # ok / fail
    rb_text: str
    gate: str
    digest_status: str


class Guard:
    """Graph nodes and routes (methods = named functions, each locked by tests; env injects clock / commands / push)."""

    def __init__(self, env: Env):
        self.env = env

    # ---- sampling
    def sample(self, s: S) -> dict:
        """Sample (with an unsettled claim `after_sample` ignores the sample and reads back)."""
        try:
            p = F.read_proc(self.env.run)
        except F.GuardError as e:
            return {"read_error": str(e), "proc": None}
        return {"read_error": "", "proc": p.as_dict() if p else None}

    def after_sample(self, s: S) -> str:
        if self.env.store.load().get("claim"):
            return "resume"
        if s.get("read_error"):
            return "error"
        return "judge" if s.get("proc") else "gone"

    def unreadable(self, s: S) -> dict:
        """Cannot read the process table: reset the consecutive count (⛔ don't splice two over-limit stretches into "consecutive"), alert after 3 in a row."""
        st = self.env.store.load()
        st["read_fail"] = int(st.get("read_fail") or 0) + 1
        st["over"] = 0
        self.env.store.save(st)
        return {"detail": s.get("read_error", ""), "alert": "read_failed" if st["read_fail"] >= 3 else "",
                "alert_key": f"read_failed|{F.day_of(self.env.now())}"}

    def gone(self, s: S) -> dict:
        """No fseventsd in the process table (launchd will start it): reset the count, record, no alert."""
        st = self.env.store.load()
        st.update(over=0, read_fail=0)
        self.env.store.save(st)
        self.env.store.append({"ts": self.env.now(), "kind": "gone"})
        return {"over_n": 0}

    # ---- consecutively over
    def judge(self, s: S) -> dict:
        st, p = self.env.store.load(), s["proc"]
        over = p["mb"] >= self.env.conf.threshold_mb
        k = "over_drill" if self.env.drill else "over"       # low-threshold drill samples ⛔ stay out of the real count (blocked by cooldown, they'd make the next beat restart early)
        st[k] = int(st.get(k) or 0) + 1 if over else 0
        st["read_fail"] = 0
        if not self.env.drill:
            st["trail"] = (list(st.get("trail") or []) + [{"ts": self.env.now(), **p}])[-12:]
        self.env.store.save(st)
        return {"over_n": st[k]}

    def after_judge(self, s: S) -> str:
        return "trigger" if s["over_n"] >= self.env.conf.rounds else "quiet"

    # ---- gates: grant / cap / cooldown
    def gate(self, s: S) -> dict:
        c, st, now = self.env.conf, self.env.store.load(), self.env.now()
        today = [t for t in st.get("restarts") or [] if F.day_of(t) == F.day_of(now)]
        last = max(st.get("restarts") or [0])
        if not c.armed:
            return {"gate": "alert", "alert": "disarmed", "alert_key": f"disarmed|{F.day_of(now)}"}
        rc, out, err = self.env.run(F.SUDO_LIST_ARGV, timeout=30)
        why = f"sudo -n -l 读不出(rc={rc}):{(err or out or '').strip()[:100]}" if rc != 0 else F.grant_problem(out)
        if why:
            return {"gate": "alert", "alert": "noauth", "detail": why, "alert_key": f"noauth|{F.day_of(now)}"}
        if len(today) >= c.max_restarts_per_day:
            return {"gate": "alert", "alert": "capped", "detail": str(len(today)), "alert_key": f"capped|{F.day_of(now)}"}
        if now - last < c.cooldown_min * 60:
            return {"gate": "cooldown"}
        return {"gate": "go"}

    def after_gate(self, s: S) -> str:
        return s["gate"]

    # ---- restart (the only root side effect)
    def restart(self, s: S) -> dict:
        """Recheck the size (⛔ don't trust the last beat's number) → record claim and count → run the one hardcoded command. Not over / unreadable = refuse, do nothing."""
        c, st = self.env.conf, self.env.store.load()
        try:
            p = F.read_proc(self.env.run)
        except F.GuardError as e:
            st["over"] = 0
            self.env.store.save(st)
            self.env.store.append({"ts": self.env.now(), "kind": "restart_refused", "why": f"recheck: cannot read the process table: {e}"})
            return {"restart": "refused"}
        now = self.env.now()                    # take the time after the recheck: the count belongs to the day of the actual action
        if p is None or p.rss_mb < c.threshold_mb:
            now_mb = "process gone" if p is None else F.fmt_mb(p.rss_mb)
            st["over"] = 0
            self.env.store.save(st)
            self.env.store.append({"ts": now, "kind": "restart_refused", "why": f"recheck: size not over the threshold ({now_mb})"})
            return {"restart": "refused"}
        st["claim"] = {"rid": f"fsevents-{int(now)}", "ts": now, "old": p.as_dict(), "drill": self.env.drill}
        st["restarts"] = [t for t in (st.get("restarts") or []) if now - t < 3 * 86400] + [now]
        self.env.store.save(st)
        rc, _, err = self.env.run(F.SUDO_ARGV, timeout=30)
        return {"restart": "sent", "kill_rc": rc, "detail": (err or "").strip()[:120]}

    def after_restart(self, s: S) -> str:
        return s["restart"]

    # ---- read back
    def readback(self, s: S) -> dict:
        """Success only when a new process (pid changed) appears with size back under healthy_mb; wait at most wait_s (slept or real elapsed, whichever first). Read-only, safe to rerun."""
        c, claim = self.env.conf, self.env.store.load()["claim"]
        old_pid = int(claim["old"]["pid"])
        wait = 0 if s.get("kill_rc") not in (None, 0) else c.wait_s
        t0, waited, last, err = self.env.now(), 0.0, None, ""
        while True:
            try:
                last, err = F.read_proc(self.env.run), ""
            except F.GuardError as e:
                last, err = None, str(e)
            if last is not None and last.pid != old_pid and last.rss_mb <= c.healthy_mb:
                return {"rb": "ok", "rb_text": "", "proc": last.as_dict()}
            left = wait - max(waited, self.env.now() - t0)       # remaining budget: the larger of slept and real time; the last sleep doesn't exceed it
            if left <= 0:
                break
            self.env.sleep(min(c.poll_s, left))
            waited += min(c.poll_s, left)
        return {"rb": "fail", "rb_text": self._why_not_back(last, err, old_pid, s), "proc": last.as_dict() if last else None}

    def _why_not_back(self, last: F.Proc | None, err: str, old_pid: int, s: S) -> str:
        if err:
            return f"重启后读不到进程表:{err}"
        if last is None:
            return "重启后进程表里没有 fseventsd"
        if last.pid == old_pid:
            return (f"进程没换(还是旧 pid {old_pid},{F.fmt_mb(last.rss_mb)})"
                    + (f";sudo 返回 {s['kill_rc']}:{s.get('detail', '')}" if s.get("kill_rc") else ""))
        return f"新进程 pid {last.pid} 的体积 {F.fmt_mb(last.rss_mb)} 还没回落到 {F.fmt_mb(self.env.conf.healthy_mb)} 以下"

    def settle(self, s: S) -> dict:
        """Settle: write the history first (once per restart), then one write "clear claim + queue alert": dying in between, the next beat reads back again, nothing lost."""
        st, now = self.env.store.load(), self.env.now()
        claim = st["claim"]
        ok = s["rb"] == "ok"
        kind = "restart_ok" if ok else "restart_failed"
        rid = claim.get("rid")
        done = [e for e in self.env.store.events(float(claim.get("ts") or 0) - 1)
                if e.get("rid") == rid and e.get("kind") in ("restart_ok", "restart_failed")]
        if done:                                 # this restart is already recorded (died after writing history, before clearing the claim): the first record wins, no second one
            ok = done[0]["kind"] == "restart_ok"
            s = {**s, "rb_text": done[0].get("why") or s.get("rb_text", "")}
        else:
            self.env.store.append({"ts": now, "kind": kind, "rid": rid, "old": claim["old"], "new": s.get("proc"),
                                   "drill": bool(claim.get("drill")), **({} if ok else {"why": s["rb_text"]})})
        st.pop("claim")
        st["over"] = 0
        if not ok:
            self._enqueue(st, "restart_failed", f"restart_failed|{rid}", s["rb_text"], claim["old"])
        self.env.store.save(st)
        return {}

    # ---- alerts: queued in state, then sent by flush
    def _enqueue(self, st: dict, reason: str, key: str, detail: str, proc: dict | None) -> None:
        if key in (st.get("alerted") or {}) or any(p["key"] == key for p in st.get("pending") or []):
            return
        today = [t for t in st.get("restarts") or [] if F.day_of(t) == F.day_of(self.env.now())]
        proc = proc or (st.get("trail") or [None])[-1]
        st["pending"] = list(st.get("pending") or []) + [
            {"key": key, "reason": reason, "detail": detail, "proc": proc, "today_n": len(today), "attempt": 0}]

    def alert(self, s: S) -> dict:
        reason = s.get("alert") or ""
        if reason:
            st = self.env.store.load()
            self._enqueue(st, reason, s.get("alert_key") or reason, s.get("detail", ""), s.get("proc"))
            self.env.store.save(st)
        return {}

    def flush(self, s: S) -> dict:
        """Send alerts queued in state (DM Alex). Removed only once sent (incl. unknown outcome); unsent ones stay, resent next beat with a new request_id."""
        st = self.env.store.load()
        left, failed, sent = [], False, False
        for p in st.get("pending") or []:
            title, body = F.alert_text(p["reason"], proc=p.get("proc"), conf=self.env.conf, detail=p.get("detail", ""),
                                       today_n=int(p.get("today_n") or 0))
            status = self.env.push(title, body, F.CATEGORY_ALERT, f"fsevents-{p['key'].replace('|', '-')}-{p['attempt']}")
            self.env.store.append({"ts": self.env.now(), "kind": "alert", "reason": p["reason"], "key": p["key"], "status": status})
            if status in SENT:
                sent = True
                st["alerted"] = dict(sorted({**(st.get("alerted") or {}), p["key"]: self.env.now()}.items(),
                                            key=lambda kv: kv[1])[-40:])
            else:
                left.append({**p, "attempt": int(p["attempt"]) + 1})
                failed = True
        if st.get("pending") or left:
            st["pending"] = left
            self.env.store.save(st)
        return {"alert_status": "failed" if failed else ("sent" if sent else "")}

    # ---- daily digest (successful restarts only go here)
    def digest(self, s: S) -> dict:
        c, st, now = self.env.conf, self.env.store.load(), self.env.now()
        if F.day_of(now) == st.get("digest_day") or F.hour_of(now) < c.digest_hour:
            return {}
        evs = [e for e in self.env.store.events(float(st.get("digest_ts") or 0)) if e.get("kind") == "restart_ok" and not e.get("drill")]
        status = "none"
        if evs:
            title, body = F.digest_text(evs)
            n = int(st.get("digest_attempt") or 0)
            batch = f"{int(evs[0]['ts'])}-{int(evs[-1]['ts'])}"      # request_id from this batch of events (not today's date: recovering a day later won't send the batch twice)
            status = self.env.push(title, body, F.CATEGORY_DIGEST, f"fsevents-digest-{batch}-{n}")
            if status not in SENT:                           # not sent: watermark unchanged, new request_id next beat
                st["digest_attempt"] = n + 1
                self.env.store.save(st)
                return {"digest_status": status or "failed"}
        st.update(digest_day=F.day_of(now), digest_ts=now, digest_attempt=0)
        self.env.store.save(st)
        return {"digest_status": status}


def build(env: Env) -> Any:
    g = Guard(env)
    return FG.build(
        S, {"sample": g.sample, "unreadable": g.unreadable, "gone": g.gone, "judge": g.judge, "gate": g.gate,
            "restart": g.restart, "readback": g.readback, "settle": g.settle, "alert": g.alert, "flush": g.flush,
            "digest": g.digest},
        entry="sample",
        edges=[("unreadable", "alert"), ("gone", "flush"), ("readback", "settle"), ("settle", "flush"),
               ("alert", "flush"), ("flush", "digest"), ("digest", FG.END)],
        branches={
            "sample": (g.after_sample, {"resume": "readback", "error": "unreadable", "judge": "judge", "gone": "gone"}),
            "judge": (g.after_judge, {"trigger": "gate", "quiet": "flush"}),
            "gate": (g.after_gate, {"go": "restart", "alert": "alert", "cooldown": "flush"}),
            "restart": (g.after_restart, {"sent": "readback", "refused": "flush"}),
        },
        name="fsevents-guard")


def run_round(env: Env) -> dict:
    """Run one beat, return the final state. Lock not obtained (another run in progress) → {"skipped": True}."""
    with env.store.lock() as got:
        if not got:
            return {"skipped": True}
        final = build(env).invoke({})
        return dict(final)


def exit_code(final: dict) -> int:
    """Process table unreadable / alert or digest not sent = 1 (service-health sees it); otherwise 0."""
    bad_digest = final.get("digest_status") not in (None, "", "none", *SENT)
    return 1 if final.get("read_error") or final.get("alert_status") == "failed" or bad_digest else 0


def main(argv: list[str] | None = None, *, env: Env | None = None) -> int:
    ap = argparse.ArgumentParser(prog="fseventsd_guard", description="fseventsd guard for friday; ⛔ no restart entry point that takes arguments")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("tick", help="run one beat (launchd every 120 s; default)")
    sub.add_parser("status", help="read-only: current size / consecutive over-limit beats / restarts today")
    sub.add_parser("check", help="read-only: verify the sudo grant (rc 0 = exactly the agreed entry, in effect)")
    sub.add_parser("sudoers", help="print the grant file content and the verify / install / uninstall commands (Alex reads and installs it once)")
    dr = sub.add_parser("drill", help="drill: run the real path with a low threshold and 1 beat (really restarts, counts today, not in the digest)")
    dr.add_argument("--threshold-mb", type=int, required=True)
    a = ap.parse_args(argv)
    cmd = a.cmd or "tick"
    if cmd == "sudoers":
        print(sudoers_help())
        return 0
    try:
        if env is None:
            env = Env(conf=F.load_conf(threshold_mb=a.threshold_mb if cmd == "drill" else None), store=F.Store(),
                      drill=cmd == "drill")
        if cmd == "status":
            print(status_text(env))
            return 0
        if cmd == "check":
            rc, out, err = env.run(F.SUDO_LIST_ARGV, timeout=30)
            why = f"sudo -n -l 读不出(rc={rc}):{(err or out or '').strip()[:100]}" if rc != 0 else F.grant_problem(out)
            print("grant OK: " + F.GRANT_LINE if not why else "grant problem: " + why)
            return 0 if not why else 1
        final = run_round(env)
    except F.GuardError as e:
        print(f"fseventsd guard: {e}", file=sys.stderr)
        return 1
    print(summary(final))
    return exit_code(final)


def sudoers_help() -> str:
    return (f"File {F.SUDOERS_FILE} (0440 root:wheel), content verbatim below; after reading it, Alex runs once on friday (verify + install):\n"
            f"{F.INSTALL_CMDS}\n\nRead back (the `check` subcommand does the same, stricter):\n  {F.VERIFY_CMD}\n\nUninstall:\n  {F.UNINSTALL_CMD}")


def status_text(env: Env) -> str:
    st = env.store.load()
    try:
        p = F.read_proc(env.run)
        now = "process gone" if p is None else f"pid {p.pid} {F.fmt_mb(p.rss_mb)} CPU {p.cpu:.0f}%"
    except F.GuardError as e:
        now = f"unreadable: {e}"
    n = len([t for t in st.get("restarts") or [] if F.day_of(t) == F.day_of(env.now())])
    return (f"fseventsd: {now}; threshold {F.fmt_mb(env.conf.threshold_mb)} × {env.conf.rounds} consecutive beats; "
            f"{int(st.get('over') or 0)} beats over so far; restarted today {n}/{env.conf.max_restarts_per_day}; "
            f"{'unsettled restart (read back next beat)' if st.get('claim') else 'no unsettled restart'}; unsent alerts queued: {len(st.get('pending') or [])}")


def summary(final: dict) -> str:
    if final.get("skipped"):
        return "another run in progress, skipping this beat"
    bits = [f"size {F.fmt_mb(final['proc']['mb'])}" if final.get("proc") else "no sample"]
    for k in ("over_n", "gate", "restart", "rb", "alert", "alert_status", "digest_status", "read_error"):
        if final.get(k):
            bits.append(f"{k}={final[k]}")
    return "fseventsd guard: " + " ".join(bits)
