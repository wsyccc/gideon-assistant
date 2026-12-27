# -*- coding: utf-8 -*-
"""One round of the MyCity community course monitor = graph `mycity-watch` (only via adapters/flowgraph). Design doc docs/design/mycity-flow.md.

    spot alerts -> log in? ─┬ yes: claim slot -> login + fetch ─┬ password rejected: stop logins ┐
                            │                                   ├ other failure: record ─────────┤
                            │                                   └ got -> parse + validate ─┬ unreadable: agent reads ┐
                            │                                                              ├ all gone: note first ───┤
                            ├ last timetable unfinished: continue ─────────────→           └ readable: accept -> reconcile into calendar (subgraph)
                            │                                              -> update adopted ones (course_change subgraph) -> messages ┤
                            └ no login ─────────────────────────────────────────────────────→ enqueue -> resend -> wrap up

No checkpointer: a new process every 15 minutes; cross-round state is the state JSON (login slot, inbox = fetched but unprocessed timetable, pending outbox).
Calendar writes / pushes go only through the executor with a request_id, so a rerun only replays. Entry `watch.run`.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TypedDict

from gideon.adapters import flowgraph as FG
from services.mycity import courses as K
from services.mycity import login as L
from services.mycity import otpmail as O
from services.mycity import spots as P
from services.mycity import theirs as T
from services.mycity import watch as W

FLOW = "mycity-watch"


class State(TypedDict, total=False):
    go: str              # route label
    payload: object      # raw response of this API call
    fail: dict           # login / fetch failure {kind, why, digest}
    unreadable: str      # why parsing failed
    courses: list        # parsed running courses (snapshot)
    notes: list          # calendar issues from reconciliation
    res: dict            # calendar result per course
    i: int               # position in the outbox
    at: int              # index of the current item


@dataclass
class Deps:
    """External actions used by one round (push / alert(title, body, rid) -> status; sync see theirs.py, None = skip)."""
    now: datetime
    real: bool
    force: bool
    fetch: Callable
    execute: Callable
    lookup: Callable
    push: Callable
    alert: Callable
    spot_fetch: Callable
    pw_digest: Callable
    agent: Callable
    save: Callable = lambda: None
    log: Callable = print
    gate: Callable | None = None
    sync: Callable | None = None


class Watch:
    def __init__(self, st: dict, deps: Deps):
        self.st, self.d = st, deps
        self.ts = deps.now.timestamp()
        self.rc = 0
        self.outbox: list[dict] = []
        self.keep: list[dict] = []
        st.setdefault("pending", [])
        st.setdefault("spots", {})
        st.setdefault("login", {})

    def _flush(self) -> None:                            # move this round's messages into the outbox before saving: nothing is lost if the process exits midway
        self.st["pending"].extend({**m, "tries": 0, "at": self.ts} for m in self.outbox)
        self.outbox.clear()
        self.d.save()

    def _say(self, title_body: tuple[str, str], category: str, **extra) -> None:
        self.outbox.append({"cat": category, "title": title_body[0], "body": title_body[1], **extra})

    # ---- nodes: alerts / login ----
    def spots(self, s: dict) -> dict:
        subs = self.st["spots"]
        for eid, sub in list(subs.items()):
            try:
                info, err = P.parse(self.d.spot_fetch(eid), eid), None
            except P.SpotError as e:
                info, err = None, e
            new, line, warn = P.step(sub, info, err, self.ts)
            if new is None:
                subs.pop(eid, None)
            else:
                subs[eid] = new
            if line:
                self._say(W.spot_message(line, P.url_of(eid), self.d.now.strftime("%H:%M")), W.CATEGORY,
                          **({"spot": eid} if line.startswith("有空位了") else {}))
            if warn:
                self._say(W.ops_message(warn, f"课程页 {P.url_of(eid)} {(new or {}).get('last_error') or ''}"), W.OPS_CATEGORY)
        return {}

    def gate(self, s: dict) -> dict:
        """Log in or not; if not: tell the owner once about a password stop, and finish last round's unfinished timetable."""
        lg = self.st["login"]
        W.align_next(lg, self.d.now)
        why = W.login_due(lg, self.d.now, self.d.pw_digest, force=self.d.force)
        if not why:
            return {"go": "login"}
        self.d.log(f"not logging in this round: {why}")
        if lg.get("bad_pw") and lg.get("alerted_pw") != lg["bad_pw"] and why.startswith("password rejected"):
            lg["alerted_pw"] = lg["bad_pw"]
            self._say(W.ops_message("MyCity 登录密码被拒了,为防锁号不再试;改好密码、存进秘密表后会自动恢复",
                                    lg.get("last_error") or ""), W.OPS_CATEGORY)
        box = self.st.get("inbox")
        if not box:
            return {"go": "skip"}
        if int(box.get("tries") or 0) >= W.RESUME_MAX:
            self.st.pop("inbox")
            self.rc = 1
            self._say(W.ops_message(f"MyCity 读到的课表处理了 {W.RESUME_MAX} 次都中断了,这份先放下,下次登录重读"),
                      W.OPS_CATEGORY)
            return {"go": "skip"}
        return {"go": "resume", "courses": box["courses"]}

    def reserve(self, s: dict) -> dict:
        lg = self.st["login"]
        lg.pop("tried_pw", None)
        digest = self.d.pw_digest()                      # fallback; a real login records the sha of the one submitted (tried_pw)
        lg.update(attempt_at=self.ts, next_at=W.login_slot(self.d.now, W.LOGIN_DAYS).timestamp())
        self._flush()                                    # claim the login slot first: exiting after the code is sent won't send another next round
        return {"fail": {"digest": digest}}

    def fetch(self, s: dict) -> dict:
        try:
            return {"payload": self.d.fetch(self.st), "go": "ok"}
        except (L.LoginError, O.OtpError) as e:
            self.rc = 1
            self.d.log(f"not logged in / not read: {e.kind} {e}")
            shape = getattr(e, "shape", None)
            if shape:
                self.d.log("login step shape: " + json.dumps(shape, ensure_ascii=False)[:600])
            return {"fail": {**s["fail"], "kind": e.kind, "why": str(e)}, "go": "password" if e.kind == "password" else "failed"}

    def _account(self, fail: dict) -> None:
        lg = self.st["login"]
        warn = W.on_fail(lg, fail["kind"], fail["why"], self.ts, lg.pop("tried_pw", None) or fail["digest"])
        if warn:
            self._say(W.ops_message(warn, lg.get("last_error") or ""), W.OPS_CATEGORY)
        self._flush()

    def stop_login(self, s: dict) -> dict:
        self._account(s["fail"])                         # record the sha of the rejected password: no login until it changes
        return {}

    def login_failed(self, s: dict) -> dict:
        self._account(s["fail"])                         # back off + report only after several in a row
        return {}

    # ---- nodes: parse / reconcile ----
    def parse(self, s: dict) -> dict:
        today = self.d.now.date()
        try:
            courses = K.parse(W.unwrap(s["payload"]))
        except K.ParseError as e:
            self.d.log(f"course data unreadable: {e}")
            return {"go": "unreadable", "unreadable": str(e)}
        cur = K.current(courses, today)
        old = self.st.get("courses") or {}
        alive = any(K.Course.from_snapshot(d).last >= today.isoformat() for d in old.values() if isinstance(d, dict))
        if not cur and alive and not self._empty_confirmed():
            return {"go": "empty"}
        return {"go": "ok", "courses": [c.snapshot() for c in cur.values()]}

    def _empty_confirmed(self) -> bool:
        """All unfinished courses suddenly gone: first treat as an API glitch, believe it only if still empty next slot (one empty read must not wipe the calendar)."""
        today, prev = self.d.now.date(), self.st.get("empty_seen")
        age = (today - datetime.fromtimestamp(prev, self.d.now.tzinfo).date()).days if prev else W.LOGIN_DAYS + 1
        recent = 0 <= age <= W.LOGIN_DAYS
        if recent and age == W.LOGIN_DAYS and self.d.now >= W.login_slot(self.d.now):
            return True
        if not recent:
            self.st["empty_seen"] = self.ts
        return False

    def _logged_in(self) -> None:
        """Only login **plus a readable timetable** counts as healthy: record ok_at, and send a recovery note if a failure was reported."""
        back = W.on_ok(self.st["login"], self.ts)
        if back:
            self._say(W.ops_message(back), W.OPS_CATEGORY)

    def format_changed(self, s: dict) -> dict:
        """Unreadable (API changed): login works (clear backoff), but no ok_at / recovery; have an agent read the redacted payload for people, no calendar writes."""
        W.login_worked(self.st["login"])
        self.rc = 1
        payload = s["payload"]
        dig = W._h(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        if self.st.get("agent_seen") != dig:
            self.st["agent_seen"] = dig
            lines = self.d.agent(W.redact(payload, W.known_names(self.st)), self.d.now.date())
            self._say(W.agent_message(lines or ["agent 也没读出课程"]), W.CATEGORY)
            self._say(W.ops_message("MyCity 课程数据格式变了,日历暂停跟进,等修", s["unreadable"]), W.OPS_CATEGORY)
        return {}

    def hold_empty(self, s: dict) -> dict:
        self._logged_in()
        self.d.log("no course read this time (there were some before), check again next slot")
        return {}

    def accept(self, s: dict) -> dict:
        """Readable timetable: save to inbox before reconciling — if the process dies midway, the next round continues without another code email."""
        self._logged_in()
        self.st.pop("empty_seen", None)
        last = self.st.get("inbox") or {}                # unfinished previous one: carry its messages over
        self.st["inbox"] = {"courses": s["courses"], "tries": 0, "lines": last.get("lines") or [], "res": last.get("res") or {}}
        self._flush()
        return {}

    def _current(self, s: dict) -> dict:
        courses = [K.Course.from_snapshot(d) for d in s["courses"]]
        return K.current(courses, self.d.now.date())

    def reconcile(self, s: dict) -> dict:
        box = self.st["inbox"]
        box["tries"] = int(box.get("tries") or 0) + 1
        self.d.save()
        d = self.d
        if d.sync is not None:                           # before reconciling, record what must follow on adopted ones (reconciling re-judges by the new timetable)
            T.queue(self.st, self._old(), self._current(s), d.now.date())
        notes, res = W.reconcile(self._current(s), self.st, execute=d.execute, lookup=d.lookup, at=d.now, real=d.real,
                                 log=d.log, gate=d.gate, save=d.save, book=box)
        return {"notes": notes, "res": res}

    def _old(self) -> dict:
        return {no: K.Course.from_snapshot(d) for no, d in (self.st.get("courses") or {}).items() if isinstance(d, dict)}

    def theirs(self, s: dict) -> dict:
        """Adopted (manually added by the owner) series are outside the calendar ledger: cancel / retime / added sessions go to the course_change subgraph."""
        if self.d.sync is None:
            return {}
        notes, res = list(s["notes"]), dict(s["res"])
        T.apply(self.st, self.d.sync, self._current(s), self.d.now.date(), notes=notes, res=res, log=self.d.log,
                say=lambda key, line: W.tell_once(self.st, key, line, self.ts))
        return {"notes": notes, "res": res}

    def report(self, s: dict) -> dict:
        cur = self._current(s)
        chs = K.changes(self._old(), cur, self.d.now.date())
        for ch in chs:
            self.d.log(ch.line)
        msg = W.course_message(chs, s["res"], s["notes"])
        if msg:
            self._say(msg, W.CATEGORY)
        self.st["courses"] = {no: c.snapshot() for no, c in cur.items()}
        self.st["checked_at"] = self.ts
        self.st.pop("inbox", None)
        self.d.log(f"read {len(cur)} currently enrolled courses")
        return {}

    # ---- nodes: enqueue / resend ----
    def queue(self, s: dict) -> dict:
        self._flush()
        return {"i": 0}

    def pick_msg(self, s: dict) -> dict:
        i, pend = s["i"], self.st["pending"]
        if i >= len(pend):
            return {"go": "done"}
        m = pend[i]
        eid = m.get("spot")
        sub = self.st["spots"].get(eid) or {} if eid else {}
        if eid and sub.get("armed", True):               # full again / unsubscribed before resend: don't send a stale "spot open"
            self.d.log(f"not resending \"{m['title']}\": the course is full again or unsubscribed")
            return {"go": "again", "i": i + 1}
        if eid and sub.get("last_error"):                # course page unreadable this round: unknown whether a spot is left, hold it
            self.keep.append(m)
            return {"go": "again", "i": i + 1}
        return {"go": "send", "i": i + 1, "at": i}

    def deliver(self, s: dict) -> dict:
        m = self.st["pending"][s["at"]]
        base = f"myr-push-{W._h(m['cat'], m['title'], m['body'], m.get('at'))}"   # includes enqueue time: the same text on another day is a new item
        rid = base if not m["tries"] else f"{base}-r{m['tries']}"
        fn = self.d.alert if m["cat"] == W.OPS_CATEGORY else self.d.push
        status = fn(m["title"], m["body"], rid)
        self.d.log(f"push \"{m['title']}\": {status}")
        return {"go": "retry" if status == "failed" and m["tries"] + 1 < W.PUSH_TRIES else "next"}

    def requeue(self, s: dict) -> dict:
        m = self.st["pending"][s["at"]]
        self.keep.append({**m, "tries": m["tries"] + 1})
        self.rc = max(self.rc, 1)
        return {}

    def finish(self, s: dict) -> dict:
        self.st["pending"] = self.keep
        cut = self.ts - W.TOLD_KEEP_DAYS * 86400
        self.st["told"] = {k: v for k, v in (self.st.get("told") or {}).items() if isinstance(v, (int, float)) and v >= cut}
        return {}

    # ---- routes ----
    def after_gate(self, s: dict) -> str:
        return s["go"]

    def after_fetch(self, s: dict) -> str:
        return s["go"]

    def after_parse(self, s: dict) -> str:
        return s["go"]

    def after_pick_msg(self, s: dict) -> str:
        return s["go"]

    def after_deliver(self, s: dict) -> str:
        return s["go"]

    def build(self):
        nodes = {"spots": self.spots, "gate": self.gate, "reserve": self.reserve, "fetch": self.fetch,
                 "stop_login": self.stop_login, "login_failed": self.login_failed, "parse": self.parse,
                 "format_changed": self.format_changed, "hold_empty": self.hold_empty, "accept": self.accept,
                 "reconcile": self.reconcile, "theirs": self.theirs, "report": self.report, "queue": self.queue,
                 "pick_msg": self.pick_msg, "deliver": self.deliver, "requeue": self.requeue, "finish": self.finish}
        branches = {
            "gate": (self.after_gate, {"login": "reserve", "resume": "reconcile", "skip": "queue"}),
            "fetch": (self.after_fetch, {"ok": "parse", "password": "stop_login", "failed": "login_failed"}),
            "parse": (self.after_parse, {"ok": "accept", "unreadable": "format_changed", "empty": "hold_empty"}),
            "pick_msg": (self.after_pick_msg, {"send": "deliver", "again": "pick_msg", "done": "finish"}),
            "deliver": (self.after_deliver, {"retry": "requeue", "next": "pick_msg"}),
        }
        edges = [("spots", "gate"), ("reserve", "fetch"), ("stop_login", "queue"), ("login_failed", "queue"),
                 ("format_changed", "queue"), ("hold_empty", "queue"), ("accept", "reconcile"), ("reconcile", "theirs"),
                 ("theirs", "report"), ("report", "queue"), ("queue", "pick_msg"), ("requeue", "pick_msg"), ("finish", FG.END)]
        return FG.build(State, nodes, entry="spots", edges=edges, branches=branches, name=FLOW)


def run(st: dict, deps: Deps) -> int:
    flow = Watch(st, deps)
    flow.build().invoke({})
    return flow.rc
