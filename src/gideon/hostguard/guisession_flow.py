# -*- coding: utf-8 -*-
"""Two graphs for self-healing friday / rusty GUI sessions (docs docs/design/gui-session.md).

`gui-watch`: once per machine per tick = probe → Spotlight (if on, turn off and read back) → session (lost / unfinished business → advance that thread).
`gui-selfheal`: one persistent thread (NAS PG) per loss; the `watch` node interrupts to wait for the next tick's observation:
judge → re-check → reboot (claim written first) → wait for boot → read back (session / dedicated browser / pm2) → restore → report / alert.
The controller runs only on server: a target reboot can't interrupt it; if the controller itself is interrupted it resumes from the checkpoint, and the claim prevents a second reboot.
Push texts and the reasons quoted in them are Chinese by design.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, TypedDict

from .. import config as C
from ..adapters import flowgraph as FG
from ..connectors._remote import RemoteOutcomeUnknown, run_node_script
from ..core.executor import BeforeEffectError
from ..timeutil import home_tz
from . import guisession as G

FLOW = "gui-selfheal"
SCRIPT = "gui_session.py"
ALERT, OPS = "hosts.gui", "hosts.gui.ops"
SENT = ("succeeded", "unknown")               # unknown = may already be delivered, ⛔ no resend
TIMEOUTS = {"probe": 90, "reboot": 200, "rehearse": 200, "spotlight": 200, "heal": 200}
SIDE_EFFECT = ("reboot", "spotlight", "heal")
CONFIRM_FRESH_S = 60                          # a re-check older than this (= process stopped midway) is void, ⛔ no reboot on a stale result
HEAL_TRIES, BLIND_S = 3, 3600                 # give up after restore definitely fails this many times; unreachable this long = watch is blind

Remote = Callable[[G.Machine, dict], dict]    # raises on failure (unknown write result = RemoteOutcomeUnknown)
Push = Callable[[str, str, str, str], str]


def default_push(title: str, body: str, category: str, request_id: str) -> str:
    from .. import notifyclient
    return notifyclient.push(title, body, category, request_id)


def ssh_remote(ctx: Any) -> Remote:
    def run(m: G.Machine, body: dict) -> dict:
        op = body["op"]
        return run_node_script(ctx, m.ssh, SCRIPT, body, side_effect=op in SIDE_EFFECT, timeout=TIMEOUTS[op])
    return run


# ---------------------------------------------------------------- local ledger (claim / in progress / push dedup)

def state_dir() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "health" / "guiheal"


class Store:
    """state.json (ongoing business, reboot claims, reminders already sent) + history.jsonl (what happened)."""

    def __init__(self, root: Path | None = None):
        self.root = root or state_dir()

    def load(self) -> dict:
        try:
            d = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            d = {}
        return {k: d.get(k, {}) for k in ("incident", "claims", "sent", "rid", "pm2", "unknown", "outbox", "pending")}   # corrupt → raise, ⛔ don't treat as empty

    def save(self, st: dict) -> None:
        """A claim must survive power loss: write temp file → fsync → rename → fsync directory."""
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.root / "state.json.tmp"
        with tmp.open("w", encoding="utf-8") as f:
            f.write(json.dumps(st, ensure_ascii=False, indent=1))
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(self.root / "state.json")
        fd = os.open(self.root, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def put(self, table: str, key: str, value: Any) -> None:
        st = self.load()
        if value is None:
            st[table].pop(key, None)
        else:
            st[table][key] = value
        for t in ("sent", "rid", "claims", "outbox"):         # keep only recent entries, no unbounded growth
            st[t] = dict(list(st[t].items())[-60:])
        self.save(st)

    def get(self, table: str, key: str) -> Any:
        return self.load()[table].get(key)

    def note(self, at: float, machine: str, kind: str, **extra: Any) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / "history.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": int(at), "machine": machine, "kind": kind, **extra}, ensure_ascii=False) + "\n")

    @contextlib.contextmanager
    def lock(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / "tick.lock").open("w") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise RuntimeError("another tick is still running") from None
            yield


@dataclass
class Env:
    conf: G.Conf
    store: Store
    remote: Remote
    push: Push = default_push
    now: Callable[[], float] = time.time
    checkpointer: Callable[[], Any] = lambda: FG.pg_checkpointer(FLOW)
    push_failed: bool = False           # this tick exits as failed (push not delivered / watch blind), visible to service-health

    def payload(self, m: G.Machine, op: str, **extra: Any) -> dict:
        return G.payload(self.conf, m, op, **extra)

    def probe(self, m: G.Machine) -> dict:
        try:
            return self.remote(m, self.payload(m, "probe"))
        except Exception as e:  # read-only: unreachable / script error have no side effect
            return {"unreachable": True, "why": str(e)[:200]}

    def once(self, key: str, title: str, body: str, category: str) -> bool:
        """Send each thing only once; not delivered → False, resend next tick with a new request_id (the old one would replay the failed receipt).
        request_id carries the first attempt time and is persisted before sending: a process dying midway reuses it (executor dedups), a recurrence gets a new one."""
        if self.store.get("sent", key):
            return True
        rid = self.store.get("rid", key)
        if not rid:
            rid = f"guiheal-{key}-{int(self.now())}"
            self.store.put("rid", key, rid)
        try:
            status = self.push(title, body, category, rid)
        except Exception as e:  # unknown whether sent: keep the rid, next tick reuses it (executor dedups / replays the receipt)
            self.store.note(self.now(), key, "push", status=f"error: {str(e)[:200]}", title=title)
            self.push_failed = True
            return False
        self.store.note(self.now(), key, "push", status=status, title=title)
        if status in SENT:
            self.store.put("sent", key, int(self.now()))      # record sent first, then drop the request_id
            self.store.put("rid", key, None)
            return True
        self.store.put("rid", key, None)
        self.push_failed = True
        return False


# ---------------------------------------------------------------- one loss (persistent thread)

class S(TypedDict, total=False):
    machine: str
    biz: str
    lost_since: float
    last_lost: float
    obs: dict
    safe_since: float | None
    confirmed_at: float
    requested_at: float | None
    boot_before: float | None
    snapshot: list | None
    transient: int
    heal_refused: int
    gave_up: str
    gave_why: str
    code: str            # reminder to send
    why: str
    then: str            # after the reminder: wait / close
    route: str
    outcome: str


class Healer:
    def __init__(self, env: Env):
        self.env = env

    def _m(self, s: S) -> G.Machine:
        return self.env.conf.machine(s["machine"])

    def _alert(self, code: str, why: str, then: str = "wait") -> dict:
        return {"route": "alert", "code": code, "why": why, "then": then}

    def _give_up(self, code: str, why: str) -> dict:
        """No more reboots for this incident; judge re-sends an undelivered reminder every tick (⛔ never stuck silently)."""
        return {**self._alert(code, why), "gave_up": code, "gave_why": why, "requested_at": None}

    def judge(self, s: S) -> dict:
        obs, c, now = s["obs"], self.env.conf, self.env.now()
        if s.get("requested_at"):
            return {"route": "verify"}
        if obs.get("session") == G.PRESENT:
            return {"route": "close", "outcome": "self-recovered"}
        if s.get("gave_up"):
            return self._alert(s["gave_up"], s.get("gave_why", ""))
        if obs.get("unreachable") or obs.get("session") != G.LOST:
            return {"route": "wait", "safe_since": None}
        out: dict = {"last_lost": now}
        since = s["lost_since"]
        if now - s.get("last_lost", since) > G.LOST_GAP_S:    # too long a gap: not continuous, count from scratch
            since = now
            out.update(lost_since=now, safe_since=None)
        if now - since < c.lost_min_s:
            return {**out, "route": "wait"}
        stop = G.blocker(obs, c)
        if stop:                                              # busy time counts only if **continuous**: reset when blocked by something else
            return {**out, "safe_since": None, **(self._alert(*stop) if stop[0] in G.ALERTING else {"route": "wait"})}
        if not obs.get("busy"):
            return {**out, "route": "confirm", "safe_since": None}
        started = out.get("safe_since", s.get("safe_since")) or now
        out["safe_since"] = started
        return {**out, "route": "confirm" if now - started >= c.busy_wait_max_s else "wait"}

    def after_judge(self, s: S) -> str:
        return s["route"]

    def watch(self, s: S) -> dict:
        """Wait for the next tick's observation (⛔ do nothing here: the whole node re-runs on resume)."""
        obs = FG.interrupt({"machine": s["machine"], "phase": "booting" if s.get("requested_at") else "lost"})
        return {"obs": obs}

    def _busy_capped(self, s: S) -> bool:
        since = s.get("safe_since")
        return bool(since) and self.env.now() - since >= self.env.conf.busy_wait_max_s

    def confirm(self, s: S) -> dict:
        """Look again on site before acting (⛔ no reboot on the previous step's observation): someone arriving / dev-harness taking over / a just-started push all count."""
        obs = self.env.probe(self._m(s))
        ok = (not obs.get("unreachable") and obs.get("session") == G.LOST
              and G.blocker(obs, self.env.conf) is None)
        out: dict = {"obs": obs, "route": "wait"}
        if obs.get("session") == G.PRESENT:
            out["last_lost"] = 0                              # it came back: next loss restarts the wait window
        if not ok:
            out["safe_since"] = None
        elif obs.get("busy") and not self._busy_capped(s):
            out["safe_since"] = s.get("safe_since") or self.env.now()
        else:
            out.update(route="reboot", confirmed_at=self.env.now())
            if not obs.get("busy"):
                out["safe_since"] = None                      # not busy right now: work just started on the target can still block
        return out

    def after_confirm(self, s: S) -> str:
        return s["route"]

    def reboot(self, s: S) -> dict:
        m, obs, now, store = self._m(s), s["obs"], self.env.now(), self.env.store
        claim = store.get("claims", s["biz"])
        if claim:                              # already sent (last process died here): ⛔ don't resend, only read back
            return {"route": "wait", "requested_at": claim["at"], "boot_before": claim["boot"],
                    "snapshot": claim["snapshot"]}
        if now - s.get("confirmed_at", 0) > CONFIRM_FRESH_S or G.blocker(obs, self.env.conf):
            return {"route": "wait"}           # resumed here: re-check expired / switch just turned off, judge afresh next tick
        seen = store.get("pm2", m.id)          # pm2 usually exits on logout: take what was last seen before the drop
        claim = {"at": now, "boot": obs.get("boot_time"),            # snapshot None = list not read (≠ there was nothing)
                 "snapshot": (obs.get("pm2") or None) if seen is None else seen}
        store.put("claims", s["biz"], claim)
        try:
            res = self.env.remote(m, self.env.payload(m, "reboot", takeover_after_s=self.env.conf.takeover_after_s,
                                                      busy_ok=self._busy_capped(s)))
        except BeforeEffectError as e:         # definitely never connected
            res = {"called": False, "why": str(e)[:200]}
        except RemoteOutcomeUnknown as e:      # shutdown probably cut ssh: treat as requested, only read back by boot time
            res = {"called": True, "rc": None, "out": str(e)[:200]}
        kind = G.classify_reboot(res)
        store.note(now, m.id, "reboot", result=kind, detail=str(res)[:300])
        if kind == "requested":
            return {"route": "wait", "requested_at": now, "boot_before": claim["boot"], "snapshot": claim["snapshot"],
                    "transient": 0}
        store.put("claims", s["biz"], None)
        detail = str(res.get("out") or res.get("why") or "").strip()[:200]
        if kind == "transient":
            n = s.get("transient", 0) + 1
            back = res.get("why") == "not-lost" or "REFUSE gui-present" in detail
            reset = {"last_lost": 0} if back else {}
            if not res.get("called") and res.get("why") != "busy":   # someone using it etc.: busy waiting no longer counts as continuous
                reset["safe_since"] = None
            if n >= self.env.conf.transient_alert_after:
                return {**self._alert("stuck", f"root 入口连续 {n} 次没放行:{detail}"), "transient": n, **reset}
            return {"route": "wait", "transient": n, **reset}
        if kind == "burned":
            return self._give_up("burned", f"root 入口按防风暴规则拒了:{detail}")
        return self._alert(kind, detail)

    def after_reboot(self, s: S) -> str:
        return s["route"]

    def _todo(self, s: S, miss: list) -> list:
        done = self.env.store.get("claims", f"{s['biz']}-heal") or []
        return sorted({x.split(":")[0] for x in miss} - set(done))

    def _may_heal(self, obs: dict) -> bool:
        """Restoring is also acting: switch off / dev-harness took over again → only watch."""
        c = self.env.conf
        return c.armed and not obs.get("off_file") and not G.dev_harness_active(obs, c)

    def verify(self, s: S) -> dict:
        """Reboot was requested: judge by the target's boot time whether it happened (⛔ don't subtract the two machines' clocks), then read back."""
        obs, c = s["obs"], self.env.conf
        waited = self.env.now() - s["requested_at"]
        boot, before = obs.get("boot_time"), s.get("boot_before")
        if obs.get("unreachable") or not boot or not before:
            if waited < c.boot_wait_s:         # can't judge: alert but keep waiting, read back once the machine returns
                return {"route": "wait"}
            return self._alert("unreachable", f"请求重启 {int(waited / 60)} 分钟了还连不上 / 读不出开机时刻")
        if boot <= before:
            if waited < c.no_reboot_s:
                return {"route": "wait"}
            if obs.get("session") == G.PRESENT:
                return {"route": "close", "outcome": "self-recovered"}
            return self._give_up("no-reboot", f"请求重启 {int(waited / 60)} 分钟了,开机时刻没变")
        if obs.get("session") != G.PRESENT:
            if waited < c.boot_wait_s:
                return {"route": "wait"}
            if obs.get("session") == G.LOST:
                return self._give_up("boot-no-gui", f"重启后 {int(waited / 60)} 分钟图形会话仍没回来")
            return self._alert("cannot-judge", f"重启后 {int(waited / 60)} 分钟还判不了会话在不在")
        miss = G.missing(obs, self._m(s), s.get("snapshot"))
        if not miss:
            return {"route": "report"}
        # restoring is also acting: switch off / dev-harness took over → only watch; after 3 failed restores stop trying (still reaches the alert)
        if self._may_heal(obs) and s.get("heal_refused", 0) < HEAL_TRIES and self._todo(s, miss):
            return {"route": "heal"}
        if waited >= c.boot_wait_s:
            return self._alert("missing", "自动重启后没回来:" + "、".join(miss), then="close")
        return {"route": "wait"}

    def after_verify(self, s: S) -> str:
        return s["route"]

    def heal(self, s: S) -> dict:
        m, store, key = self._m(s), self.env.store, f"{s['biz']}-heal"
        if not self._may_heal(s["obs"]):       # resumed here: the switch may have just been turned off
            return {}
        todo = self._todo(s, G.missing(s["obs"], m, s.get("snapshot")))
        before = store.get("claims", key) or []
        store.put("claims", key, [*before, *todo])             # record before restoring: ⛔ no re-restore if it dies midway
        failed: set = set()                    # definitely not started: doesn't count as restored, retry next tick
        try:
            res = self.env.remote(m, self.env.payload(m, "heal", heal=todo,
                                                      takeover_after_s=self.env.conf.takeover_after_s))
            if res.get("why") and not res.get("done"):                 # target says plainly it did nothing
                failed = set(todo)
            else:                                                       # rc None = timeout etc., outcome unknown: counts as restored
                failed = {d.get("item") for d in res.get("done") or [] if d.get("rc") not in (0, None)}
        except BeforeEffectError as e:         # definitely never connected
            res, failed = {"error": str(e)[:200]}, set(todo)
        except Exception as e:  # whether it started shows in next tick's read-back
            res = {"error": str(e)[:200]}
        store.note(self.env.now(), m.id, "heal", items=todo, detail=str(res)[:300])
        if not failed:
            return {}
        store.put("claims", key, [*before, *(x for x in todo if x not in failed)])
        return {"heal_refused": s.get("heal_refused", 0) + 1}

    def alert(self, s: S) -> dict:
        title, body = G.alert_text(s["machine"], s["code"], s["why"])
        sent = self.env.once(f"{s['biz']}-{s['code']}", title, body, ALERT)
        return {"route": s["then"] if sent else "wait"}

    def after_alert(self, s: S) -> str:
        return s["route"]

    def report(self, s: S) -> dict:
        heals = self.env.store.get("claims", f"{s['biz']}-heal") or []
        title, body = G.report_text(s["machine"], int((s["requested_at"] - s["lost_since"]) / 60), heals,
                                    pm2_unknown=s.get("snapshot") is None)
        sent = self.env.once(f"{s['biz']}-report", title, body, OPS)
        return {"route": "close" if sent else "wait", "outcome": "rebooted"}

    def after_report(self, s: S) -> str:
        return s["route"]

    def close(self, s: S) -> dict:
        outcome = s.get("outcome") or "gave-up"
        self.env.store.note(self.env.now(), s["machine"], "closed", biz=s["biz"], outcome=outcome)
        return {"outcome": outcome}


def build_incident(env: Env, checkpointer: Any):
    h = Healer(env)
    nodes = {"judge": h.judge, "watch": h.watch, "confirm": h.confirm, "reboot": h.reboot, "verify": h.verify,
             "heal": h.heal, "alert": h.alert, "report": h.report, "close": h.close}
    return FG.build(
        S, nodes, entry="judge", edges=[("watch", "judge"), ("heal", "watch"), ("close", FG.END)],
        branches={
            "judge": (h.after_judge, {"wait": "watch", "confirm": "confirm", "verify": "verify", "alert": "alert",
                                      "close": "close"}),
            "confirm": (h.after_confirm, {"reboot": "reboot", "wait": "watch"}),
            "reboot": (h.after_reboot, {"wait": "watch", "alert": "alert"}),
            "verify": (h.after_verify, {"wait": "watch", "heal": "heal", "alert": "alert", "report": "report",
                                        "close": "close"}),
            "alert": (h.after_alert, {"wait": "watch", "close": "close"}),
            "report": (h.after_report, {"wait": "watch", "close": "close"}),
        },
        checkpointer=checkpointer, name=FLOW)


def drive(env: Env, mid: str, obs: dict) -> str:
    """Hand this tick's observation to the machine's open thread (start one if none); returns the thread status."""
    biz = env.store.get("incident", mid)
    if not biz:
        biz = f"{mid}-{int(env.now())}"
        env.store.put("incident", mid, biz)
        env.store.note(env.now(), mid, "lost", biz=biz, evidence=obs.get("evidence"))
    with env.checkpointer() as cp:
        app = build_incident(env, cp)
        r = FG.run_thread(app, FLOW, biz, {"machine": mid, "biz": biz, "lost_since": env.now(), "obs": obs})
        if r.status == "interrupted" and not r.ran:          # the old thread is waiting for this tick's observation
            r = FG.run_thread(app, FLOW, biz, resume=obs)
    if r.status == "done":
        env.store.put("incident", mid, None)
    return r.status


# ---------------------------------------------------------------- per tick per machine

class W(TypedDict, total=False):
    machine: str
    obs: dict
    note: str


class Watcher:
    def __init__(self, env: Env):
        self.env = env

    def probe(self, s: W) -> dict:
        return {"obs": self.env.probe(self.env.conf.machine(s["machine"])), "note": ""}

    def after_probe(self, s: W) -> str:
        return "session" if s["obs"].get("unreachable") else "spotlight"

    def spotlight(self, s: W) -> dict:
        """If on, turn it off via the root entry and read back (watch only while dev-harness still manages); also check the root entry still works."""
        env, obs, mid = self.env, s["obs"], s["machine"]
        now, day = env.now(), _day(env.now())
        spot, was = obs.get("spotlight") or {}, env.store.get("pending", mid)
        if was and all(spot.get(v) == "off" for v in was):     # acted last tick but didn't record the result (process stopped midway)
            self._spot_closed(mid, was)
        self._flush(mid)
        if obs.get("entry") != "ok":
            env.once(f"{mid}-entry", *G.alert_text(mid, "no-entry-idle", f"root 入口:{obs.get('entry')}"), ALERT)
        elif env.store.get("sent", f"{mid}-entry"):
            env.store.put("sent", f"{mid}-entry", None)
        if G.dev_harness_active(obs, env.conf) or not env.conf.armed or obs.get("off_file"):
            return {}
        other = obs.get("other_indexed") or []
        if other:
            env.once(f"{mid}-spotlight-other-{day}",
                     *G.alert_text(mid, "spotlight-other", "开着索引的卷:" + "、".join(other)), ALERT)
        on = [v for v, st in (obs.get("spotlight") or {}).items() if st == "on"]
        if not on or obs.get("entry") != "ok":
            return {}
        m = env.conf.machine(mid)
        env.store.put("pending", mid, on)
        try:
            res = env.remote(m, env.payload(m, "spotlight", takeover_after_s=env.conf.takeover_after_s))
        except Exception as e:  # outcome unknown: re-read the state next tick
            res = {"spotlight": {}, "out": str(e)[:200]}
        if res.get("called") is False:             # target found on site that dev-harness took over again / switch turned off
            env.store.put("pending", mid, None)
            return {}
        vols = res.get("spotlight") or {}
        fixed = bool(vols) and all(vols.get(v) == "off" for v in on)
        env.store.note(now, mid, "spotlight", was=on, fixed=fixed, detail=str(res.get("out"))[:300])
        if fixed:
            self._spot_closed(mid, on)
            self._flush(mid)
        else:
            env.once(f"{mid}-spotlight-{day}",
                     *G.alert_text(mid, "spotlight", f"{'、'.join(on)} 关不掉:{str(res.get('out'))[:200]}"), ALERT)
        return {"note": "spotlight=" + ("fixed" if fixed else "failed")}

    def _spot_closed(self, mid: str, was: list) -> None:
        """The "on" state is gone next tick: persist the notice first, resend next tick if undelivered."""
        store = self.env.store
        store.put("outbox", f"{mid}-spotlight-fixed-{int(self.env.now())}",
                  [f"{mid}:Spotlight 已关回去",
                   f"{'、'.join(was)} 的索引被打开过(多半是系统更新),已关掉并读回确认。"])
        store.put("pending", mid, None)

    def _flush(self, mid: str) -> None:
        """Notices for one-off events (not visible from current state afterwards): kept until delivered."""
        for key, (title, body) in list(self.env.store.load()["outbox"].items()):
            if key.startswith(f"{mid}-") and self.env.once(key, title, body, OPS):
                self.env.store.put("outbox", key, None)

    def _blind(self, mid: str, why: str) -> None:
        """Unreachable all along = the watch is useless: after 1 hour say it once that day, and fail this tick."""
        env, key = self.env, f"{mid}-blind"
        since = env.store.get("unknown", key)
        if not since:
            env.store.put("unknown", key, env.now())
        elif env.now() - since >= BLIND_S:
            env.once(f"{key}-{_day(env.now())}",
                     *G.alert_text(mid, "blind", f"一小时多连不上或读不出现状:{why}"), ALERT)
            env.push_failed = True

    def _judgeable(self, mid: str, obs: dict) -> None:
        """Session presence undecidable (with or without open business) for 1 hour → say it once that day, fail this tick."""
        env, store = self.env, self.env.store
        if obs.get("session") == G.UNKNOWN:
            since = store.get("unknown", mid)
            if not since:
                store.put("unknown", mid, env.now())
            elif env.now() - since >= 3600:
                why = f"一小时多判不了图形会话在不在({obs.get('evidence')}),这期间不会自动恢复"
                env.once(f"{mid}-unknown-{_day(env.now())}", *G.alert_text(mid, "cannot-judge", why), ALERT)
                env.push_failed = True
        elif store.get("unknown", mid):
            store.put("unknown", mid, None)

    def _remember(self, mid: str, obs: dict) -> None:
        """Session present: record the online pm2 (read back against it after a reboot)."""
        store = self.env.store
        if obs.get("session") == G.PRESENT and obs.get("pm2") is not None and obs["pm2"] != store.get("pm2", mid):
            store.put("pm2", mid, obs["pm2"])

    def session(self, s: W) -> dict:
        obs, mid = s["obs"], s["machine"]
        note = s.get("note", "")
        open_one = self.env.store.get("incident", mid)
        if not obs.get("unreachable"):
            self._judgeable(mid, obs)
            if self.env.store.get("unknown", f"{mid}-blind"):
                self.env.store.put("unknown", f"{mid}-blind", None)
        elif not (open_one and self.env.store.get("claims", open_one)):   # ones with a requested reboot are alerted by the read-back line
            self._blind(mid, str(obs.get("why")))
        if obs.get("unreachable") and not open_one:
            return {"note": f"unreachable: {obs.get('why')}"}
        if not open_one and obs.get("session") != G.LOST:
            self._remember(mid, obs)
            return {"note": f"session {obs.get('session')} {note}".strip()}
        try:
            status = drive(self.env, mid, obs)
            if status == "done":
                self._remember(mid, obs)
        except Exception as e:                 # usually the checkpoint DB is unreachable: self-heal can't advance, Alex must know
            self.env.once(f"{mid}-store-{_day(self.env.now())}", f"{mid}:图形会话丢了但自愈跑不起来",
                          f"{str(e)[:200]}\n屏幕共享登录一次,或让 Gideon 查检查点库。", ALERT)
            self.env.push_failed = True
            return {"note": f"self-heal thread cannot run: {e}"}
        return {"note": f"session {obs.get('session', 'unreachable')}, incident {status} {note}".strip()}


def _day(now: float) -> str:
    return datetime.fromtimestamp(now, home_tz()).strftime("%Y%m%d")


def build_watch(env: Env):
    w = Watcher(env)
    return FG.build(
        W, {"probe": w.probe, "spotlight": w.spotlight, "session": w.session}, entry="probe",
        edges=[("spotlight", "session"), ("session", FG.END)],
        branches={"probe": (w.after_probe, {"spotlight": "spotlight", "session": "session"})},
        name="gui-watch")


def tick(env: Env) -> dict[str, str]:
    """One tick: run gui-watch for each machine; one failing doesn't block the other."""
    app, out = build_watch(env), {}
    for m in env.conf.machines:
        try:
            out[m.id] = app.invoke({"machine": m.id}).get("note", "")
        except Exception as e:
            env.push_failed = True             # make this tick exit as failed so service-health sees it
            out[m.id] = f"error: {type(e).__name__}: {e}"
    return out


# ---------------------------------------------------------------- entry

def default_env() -> Env:
    from types import SimpleNamespace

    from ..core.executor import run_cmd
    registry = C.load(check_handlers=False)
    conf = G.load_conf(registry=registry)
    return Env(conf=conf, store=Store(), remote=ssh_remote(SimpleNamespace(run=run_cmd, registry=registry)))


def _status(env: Env) -> None:
    for m in env.conf.machines:
        obs = env.probe(m)
        if obs.get("unreachable"):
            print(f"[{m.id}] unreachable: {obs.get('why')}")
            continue
        who = "dev-harness's copy is running (watch only here)" if G.dev_harness_active(obs, env.conf) else "Gideon in charge"
        stop = G.blocker(obs, env.conf)
        hid = obs.get("hid_idle_s")
        print(f"[{m.id}] session {obs['session']} ({obs['evidence']}); {who}")
        print(f"  root entry {obs['entry']}; auto login {obs['autologin_ok']}; keyboard/mouse idle "
              f"{'unreadable' if hid is None else f'{hid:.0f}s'}; screen sharing {obs['screen_share']}; running {obs['busy'] or 'none'}")
        print(f"  Spotlight {obs['spotlight']}; other indexed volumes {obs['other_indexed'] or 'none'}")
        print(f"  dedicated browser {obs['browser']}; pm2 online {obs['pm2']}")
        print(f"  if it dropped to the login screen now, blocked by: {stop[0] + ' ' + stop[1] if stop else 'nothing'}; "
              f"open business: {env.store.get('incident', m.id) or 'none'}")


def _rehearse(env: Env, only: str) -> int:
    """rc 0 = every machine answered with the root script's own words (sudo refused / unreachable / no such machine = 1)."""
    picked = [m for m in env.conf.machines if not only or m.id == only]
    if not picked:
        print(f"⛔ no such machine: {only}")
        return 1
    rc = 0
    for m in picked:
        try:
            res = env.remote(m, env.payload(m, "rehearse"))
            out = str(res.get("out")).strip()
            print(f"[{m.id}] root dry-run rc={res.get('rc')}:{out}")
            rc = rc if "devharness-gui reboot-if-no-gui:" in out else 1
        except Exception as e:
            print(f"[{m.id}] call failed: {e}")
            rc = 1
    return rc


def main(argv: list[str] | None = None, *, env: Env | None = None, here: str = "") -> int:
    ap = argparse.ArgumentParser(prog="gui_session", description="friday / rusty GUI session self-healing")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("tick", help="run one tick (server timer; default)")
    sub.add_parser("status", help="read-only: current state of both machines, and what would block if a session were lost")
    rh = sub.add_parser("rehearse", help="only run the target's root entry with --dry-run (no reboot)")
    rh.add_argument("--machine", default="")
    a = ap.parse_args(argv)
    env = env or default_env()
    if a.cmd == "status":
        _status(env)
        return 0
    if a.cmd == "rehearse":
        return _rehearse(env, a.machine)
    if not here:
        from ..hostid import host_id
        here = host_id()
    if here != env.conf.controller:
        print(f"⛔ tick runs only on {env.conf.controller} (this host is {here}): two controllers would act at once", file=sys.stderr)
        return 1
    try:
        with env.store.lock():
            out = tick(env)
    except RuntimeError as e:
        print(f"⛔ {e}", file=sys.stderr)
        return 1
    print(" | ".join(f"{k}: {v}" for k, v in out.items()))
    return 1 if env.push_failed else 0
