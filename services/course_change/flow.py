# -*- coding: utf-8 -*-
"""Generic subgraph `course-change`: class / cancellation changes → update the family calendar automatically (only via adapters/flowgraph). Docs: docs/design/course-change.md.

    extract (source text → structured changes) → match (read the family calendar, per item verdict auto / ask / noop) → decide
      ├─ auto → conflict (added / moved-to times pass the conflict subgraph conflict.gate first; clashes with Mia's plans → clash decision card, no write;
      │        check failed / card not sent → nothing written, status=unreadable, the source retries next round)
      │        → act (executor write, idempotent by request_id) → readback (by receipt: new / replayed / unknown / failed)
      │           → notify (tell Alex + Sam afterwards, new writes start an "undo" thread) → [vague ones left → ask]
      ├─ ask  → ask (writable ones start a decision thread = decidegraph card; unmatched ones are only reported)
      └─ nothing to change / dry-run → end

Sources only adapt for extract: `run(notice, deps)`, notice = {source, ref, sent, subject, text, sender, org?, course?, label?, category?,
changes? (structured sources give them, trusted = not checked against the text)}. The main graph has no checkpointer: calendar writes / pushes / threads are idempotent by request_id / thread id derived from event identity,
rerunning a notice (or several sources saying it) only replays; the two waits for Alex's button live in the PG threads of `cards.py`.

Family-facing pushes, card reasons and status details are Chinese by design.
"""
from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import TypedDict

ROOT = Path(__file__).resolve().parents[2]
for _p in (ROOT / "src", ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from gideon.adapters import flowgraph as FG

from services.course_change import core as K

FLOW = "course-change"
CONF = ROOT / "config" / "course_change.toml"
CHUNK = 62                                       # upper limit of calendar.events days
DEFAULT_CATEGORY = "gmail.course"                # class-notice group (Alex + Sam); [notify].default in the config wins
OK = ("succeeded",)
UNKNOWN = ("unknown", "running")


class State(TypedDict, total=False):
    notice: dict
    today: str
    changes: list        # normalised changes (core.parse_changes)
    plans: list          # per-item verdicts {verdict, reason, ops, label, change}
    auto: list           # to write (deduped by dedup key)
    asks: list           # to ask (including failed auto writes)
    held: list           # clashing with Mia's plans, waiting on the clash decision card (conflict node)
    results: list        # act receipt summaries
    fresh: list          # newly written this time (notify afterwards + undo)
    unknown: list        # submitted, outcome unknown (never rerun)
    dups: list           # executor replay = already written by another source / last round (no new notice)
    status: str          # extract_failed / unreadable / none / done / dry
    detail: str
    notified: str
    undo: dict
    asked: dict


@dataclass
class Deps:
    """External actions of the main graph (production `real_deps`; tests inject fakes)."""
    extract: Callable[[dict, date, list], dict | None]
    read_events: Callable[[date, int], list | None]
    execute: Callable[[str, dict, str], dict]          # → {status, result, message, replayed}
    push: Callable[[str, str, str, str], str]          # (title, body, category, request_id) → status
    start_undo: Callable[[dict], dict]
    start_ask: Callable[[dict], dict]
    conf: dict = field(default_factory=dict)
    write: bool = True
    gate: Callable[[dict, date], dict] | None = None   # conflict-check subgraph (conflict.gate); None = no check (only old tests that write no new time)


def new_of(op: dict, source: str) -> dict | None:
    """One write plan → the "new class" for the conflict check: adding a session = that session; moving = the new time; cancel → None (occupies no new time)."""
    from datetime import datetime as _dt
    if op.get("kind") == "add":
        a = _dt.fromisoformat(op["at"])
        b = a + timedelta(minutes=int(op["params"].get("duration_min") or 60))
    elif op.get("kind") == "move":
        a, b = _dt.fromisoformat(op["new_start"]), _dt.fromisoformat(op["params"]["new_end"])
    else:
        return None
    # identity includes the new time: a decision on moving to A (notably "don't add") does not carry over to a later move to B
    return {"key": f"{op['key']}@{a.isoformat()}~{b.isoformat()}", "source": source,
            "title": op.get("title") or op.get("label") or op.get("what") or op["params"].get("title") or "这节课",
            "slots": [{"start": a.isoformat(), "end": b.isoformat()}], "uids": [op.get("uid", "")],
            "ops": [{"cap": op["cap"], "params": op["params"], "rid": op["rid"], "what": op.get("what", "")}]}


def load_conf(path: Path = CONF) -> dict:
    import tomllib
    return tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _h(obj) -> str:
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:12]


def source_label(n: dict) -> str:
    return str(n.get("label") or f"{n.get('source') or '来源'}「{(n.get('subject') or '')[:60]}」")


class CourseFlow:
    """One call binds one set of Deps; the graph shape is the same for every source."""

    def __init__(self, deps: Deps):
        self.d = deps
        self.conf = deps.conf or {}

    def _today(self, s: dict) -> date:
        return date.fromisoformat(s["today"])

    # ---- nodes ----
    def extract(self, s: dict) -> dict:
        n = s["notice"]
        if n.get("changes") is not None:                   # structured sources (school calendar snapshot / MyCity registration) give them directly
            return {"changes": K.parse_changes(n["changes"], trusted=bool(n.get("trusted")))}
        try:
            data = self.d.extract(n, self._today(s), list(self.conf.get("course") or []))
        except Exception as e:  # deliberately broad -- model / runner raising = not extracted this round, the source retries the same notice
            data, why = None, f"{type(e).__name__}: {str(e)[:160]}"
        else:
            why = "模型三档都没给出合格结果"
        if data is None:
            return {"changes": [], "status": "extract_failed", "detail": why}
        return {"changes": K.parse_changes(data)}

    def match(self, s: dict) -> dict:
        today = self._today(s)
        days = [d for ch in s.get("changes") or [] for d in K.change_days(ch)]
        win = K.read_window(days, int(self.conf.get("read_pad_days", 7)))
        events: list = []
        if win is not None:
            got = self._read(*win)
            if got is None:
                return {"status": "unreadable", "detail": "家庭日历读不了,这轮没改(来源下轮再来)"}
            events = got
        courses = list(self.conf.get("course") or [])
        return {"plans": [K.plan_change(ch, s["notice"], courses, events, today, self.conf) for ch in s.get("changes") or []]}

    def _read(self, start: date, days: int) -> list | None:
        out, seen = [], set()
        while days > 0:
            n = min(CHUNK, days)
            got = self.d.read_events(start, n)
            if got is None:
                return None
            for e in got:
                k = (e.get("uid"), e.get("start"), e.get("recurrence_id"))
                if k not in seen:
                    seen.add(k)
                    out.append(e)
            start, days = start + timedelta(days=n), days - n
        return out

    def decide(self, s: dict) -> dict:
        asks, by_key, owner = [], {}, {}
        for p in s.get("plans") or []:
            if p["verdict"] == "auto":
                for op in p["ops"]:                           # dedup key = class series + date + change type (repeats within one mail written once)
                    by_key.setdefault(op["key"], []).append({**op, "label": p.get("label", "")})
                    owner.setdefault(op["key"], p)
            elif p["verdict"] == "ask":
                asks.append(p)
        auto = []
        for key, ops in by_key.items():
            uniq = list({_h([op["cap"], op["params"]]): op for op in ops}.values())
            if len(uniq) == 1:
                auto.append(uniq[0])
            else:                                             # one session changed two different ways in one mail → never pick one to write, ask
                asks.append({**owner[key], "verdict": "ask", "ops": uniq,
                             "reason": f"同一节课这条通知里说了 {len(uniq)} 种改法,没自动改"})
        return {"auto": auto, "asks": asks, "status": "done" if self.d.write else "dry"}

    def conflict(self, s: dict) -> dict:
        """Added / moved-to writes pass the conflict subgraph (`conflict.gate`) first: clashes with Mia's plans → not written,
        the clash decision card asks Alex (it carries this write; written with the original request_id if Alex picks "add anyway / stop the old one"); decided "don't add" → dropped;
        calendar unreadable / clash card not sent → nothing of the notice is written this round, status=unreadable (source retries; never turn it into a plain decision card -- clicking that skips the conflict check)."""
        if self.d.gate is None:
            return {}
        keep, held, asks, retry = [], [], list(s.get("asks") or []), []
        for op in s.get("auto") or []:
            new = new_of(op, source_label(s["notice"]))
            if new is None:
                keep.append(op)
                continue
            try:
                g = self.d.gate(new, self._today(s)) or {}
            except Exception as e:  # deliberately broad -- conflict check failed: never write as if there were no clash or turn into a decision card
                g = {"verdict": "unreadable", "reason": f"查冲突出错({type(e).__name__})"}
            v = g.get("verdict")
            if v == "clear":
                keep.append(op)
            elif v == "unreadable" or (v == "held" and g.get("unsent")) or v not in ("held", "skip"):
                retry.append(f"{op.get('label') or op.get('cap')}:{g.get('reason') or v}")
            else:
                held.append({**op, "conflict": v, "conflict_reason": str(g.get("reason") or "")})
        if retry:
            return {"status": "unreadable", "auto": [], "asks": [], "held": held,
                    "detail": ("冲突检查没做完,这轮没改(来源下轮再来):" + ";".join(retry))[:300]}
        return {"auto": keep, "asks": asks, "held": held}

    def act(self, s: dict) -> dict:
        out = []
        for op in s.get("auto") or []:
            try:
                r = self.d.execute(op["cap"], op["params"], op["rid"])
            except Exception as e:  # deliberately broad -- executor not built / raised: unknown whether written, treat as unknown (never rerun)
                r = {"status": "unknown", "message": f"执行异常 {type(e).__name__}", "replayed": False}
            out.append({**op, "status": str(r.get("status") or "unknown"), "replayed": bool(r.get("replayed")),
                        "detail": str(r.get("message") or "")[:300]})
        return {"results": out}

    def readback(self, s: dict) -> dict:
        """Three outcomes by executor receipt (writeflow already read back): new → notify + undo; replay → written elsewhere, silent; unknown → report, never rerun; failed → decision card."""
        fresh, unknown, dups, asks = [], [], [], list(s.get("asks") or [])
        for r in s.get("results") or []:
            if r["status"] in OK:
                (dups if r["replayed"] else fresh).append(r)
            elif r["status"] in UNKNOWN:
                (dups if r["replayed"] else unknown).append(r)
            else:
                why = "跟之前另一条通知要改的不一样" if "已用于另一个请求" in r["detail"] else r["detail"] or r["status"]
                asks.append({"verdict": "ask", "reason": f"自动改没成:{why}", "label": r.get("label", ""), "change": {},
                             "ops": [{k: v for k, v in r.items() if k not in ("status", "replayed", "detail")}]})
        return {"fresh": fresh, "unknown": unknown, "dups": dups, "asks": asks}

    def notify(self, s: dict) -> dict:
        n, fresh, unknown = s["notice"], s.get("fresh") or [], s.get("unknown") or []
        lines = [f"- {r['what']} —— {r['done']}" for r in fresh]
        lines += [f"- {r['what']} —— ⚠️ 已提交但没核到结果(⛔ 别重发;请看一眼日历,读回晚核到会另行告知)" for r in unknown]
        tail = "\n不对的话 Alex 在「Gideon 系统」私信卡上点「撤销」。" if fresh else ""
        body = f"来源:{source_label(n)}\n" + "\n".join(lines) + tail
        rid = f"course-chg-note:{_h(sorted(r['rid'] for r in fresh + unknown))}"
        try:
            st = self.d.push("课程变动:已按通知改家庭日历", body, self._category(n), rid)
        except Exception as e:  # deliberately broad -- a failed notice does not change the verdict of a written calendar
            st = f"error:{type(e).__name__}"
        undo: dict = {}
        if fresh:
            batch = {"ops": [{k: v for k, v in r.items() if k not in ("status", "replayed", "detail")} for r in fresh],
                     "source": source_label(n), "category": self._category(n), "day": s["today"]}
            try:
                undo = self.d.start_undo(batch) or {}
            except Exception as e:  # deliberately broad -- an undo card not sent does not affect what was written (the afterwards notice still says it)
                undo = {"error": f"{type(e).__name__}: {str(e)[:160]}"}
        return {"notified": st, "undo": undo}

    def ask(self, s: dict) -> dict:
        """Vague / unmatched: writable ones start a decision thread (button card, one thread per set of dedup keys); unmatched ones are reported (nothing changed, please look)."""
        n, asks = s["notice"], s.get("asks") or []
        exe, info = [p for p in asks if p.get("ops")], [p for p in asks if not p.get("ops")]
        asked: dict = {}
        if exe:
            try:
                asked = self.d.start_ask({"items": exe, "source": source_label(n), "category": self._category(n), "day": s["today"]}) or {}
            except Exception as e:  # deliberately broad -- card not sent: record it, the source retries (thread id from dedup keys, no duplicates)
                asked = {"error": f"{type(e).__name__}: {str(e)[:160]}"}
        if info:
            lines = [f"- {p.get('label') or (p.get('change') or {}).get('course') or '课程'}:"
                     f"{(p.get('change') or {}).get('summary_zh') or ''} —— 没改日历({p['reason']})" for p in info]
            rid = f"course-chg-info:{_h([p.get('reason') for p in info] + [p.get('change') for p in info])}"
            try:
                self.d.push("课程变动:拿不准,没改日历", f"来源:{source_label(n)}\n" + "\n".join(lines) + "\n请看一眼原通知,需要的话自己改日历。",
                            self._category(n), rid)
            except Exception:  # deliberately broad -- failing to report does not affect the verdict (same notice has the same request_id next round, executor dedups 24h)
                pass
        return {"asked": asked}

    def _category(self, n: dict) -> str:
        return str(n.get("category") or (self.conf.get("notify") or {}).get("default") or DEFAULT_CATEGORY)

    # ---- routing ----
    def after_extract(self, s: dict) -> str:
        if s.get("status") == "extract_failed":
            return "failed"
        return "match" if s.get("changes") else "none"

    def after_match(self, s: dict) -> str:
        return "unreadable" if s.get("status") == "unreadable" else "decide"

    def after_decide(self, s: dict) -> str:
        if not self.d.write:
            return "dry"
        if s.get("auto"):
            return "auto"
        return "ask" if s.get("asks") else "nothing"

    def after_conflict(self, s: dict) -> str:
        if s.get("status") == "unreadable":
            return "retry"
        if s.get("auto"):
            return "auto"
        return "ask" if s.get("asks") else "nothing"

    def after_readback(self, s: dict) -> str:
        if s.get("fresh") or s.get("unknown"):
            return "notify"
        return "ask" if s.get("asks") else "dup"

    def after_notify(self, s: dict) -> str:
        return "ask" if s.get("asks") else "end"

    def build(self):
        nodes = {"extract": self.extract, "match": self.match, "decide": self.decide, "conflict": self.conflict, "act": self.act,
                 "readback": self.readback, "notify": self.notify, "ask": self.ask}
        branches = {
            "extract": (self.after_extract, {"match": "match", "none": FG.END, "failed": FG.END}),
            "match": (self.after_match, {"decide": "decide", "unreadable": FG.END}),
            "decide": (self.after_decide, {"auto": "conflict", "ask": "ask", "nothing": FG.END, "dry": FG.END}),
            "conflict": (self.after_conflict, {"auto": "act", "ask": "ask", "nothing": FG.END, "retry": FG.END}),
            "readback": (self.after_readback, {"notify": "notify", "ask": "ask", "dup": FG.END}),
            "notify": (self.after_notify, {"ask": "ask", "end": FG.END}),
        }
        return FG.build(State, nodes, entry="extract", edges=[("act", "readback"), ("ask", FG.END)],
                        branches=branches, name=FLOW)


def run(notice: dict, deps: Deps, *, today: date | None = None) -> dict:
    """Entry for all sources: run one notice through the subgraph → final state (plans / fresh / asks / status…)."""
    from zoneinfo import ZoneInfo
    from datetime import datetime
    t = today or datetime.now(ZoneInfo("America/Vancouver")).date()
    if not deps.conf:
        deps.conf = load_conf()
    return CourseFlow(deps).build().invoke({"notice": dict(notice), "today": t.isoformat()})


# ---------------------------------------------------------------- production dependencies (server; via the executor)

def _executor():
    from gideon import config as C
    from gideon.core.executor import Executor
    from gideon.core.store import Store
    return Executor(C.load(), Store())


def execute_real(cap: str, params: dict, rid: str) -> dict:
    import getpass
    out = _executor().execute(cap, params, principal_kind="cli", principal_id=getpass.getuser(), request_id=rid)
    rec = out.receipt
    return {"status": out.status, "message": str(out.message)[:300], "replayed": bool(getattr(rec, "replayed", False)),
            "result": (rec.result if rec is not None and isinstance(rec.result, dict) else {})}


def read_events_real(start: date, days: int) -> list | None:
    import getpass
    import uuid
    out = _executor().execute("calendar.events", {"calendar": "family", "start": start.isoformat(), "days": min(CHUNK, max(1, days))},
                              principal_kind="cli", principal_id=getpass.getuser(), request_id=f"r-coursechg-{uuid.uuid4().hex[:12]}")
    if out.status != "succeeded" or out.receipt is None:
        return None
    return list((out.receipt.result or {}).get("events") or [])


def push_real(title: str, body: str, category: str, rid: str) -> str:
    from gideon import notifyclient
    return notifyclient.push(title, body, category, request_id=rid)


def real_deps(*, write: bool) -> Deps:
    from services.course_change import cards as CD
    from services.course_change.extract import extract_real
    from services.course_change import conflict as X
    conf = load_conf()
    cx = X.real_deps(write=write, conf=conf)
    return Deps(extract=extract_real, read_events=read_events_real, execute=execute_real, push=push_real,
                start_undo=CD.start_undo_real, start_ask=CD.start_ask_real, conf=conf, write=write,
                gate=lambda new, today: X.gate(new, cx, today=today))


def main(argv=None) -> int:
    """Run one notice by hand (live testing): dry-run by default (read calendar + judge, no write or push), --write writes for real."""
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--text-file", required=True, help="notice body (plain text file)")
    ap.add_argument("--subject", default="")
    ap.add_argument("--sender", default="")
    ap.add_argument("--sent", default="", help="send date YYYY-MM-DD")
    ap.add_argument("--source", default="manual")
    ap.add_argument("--ref", default="")
    ap.add_argument("--today", default="", help="date to judge as (replaying old notices) YYYY-MM-DD")
    ap.add_argument("--write", action="store_true", help="really write the calendar + notify (default: judge only)")
    a = ap.parse_args(argv)
    notice = {"source": a.source, "ref": a.ref or a.text_file, "sent": a.sent, "subject": a.subject, "sender": a.sender,
              "text": Path(a.text_file).read_text(encoding="utf-8")}
    out = run(notice, real_deps(write=a.write), today=date.fromisoformat(a.today) if a.today else None)
    keep = ("status", "detail", "changes", "plans", "fresh", "unknown", "dups", "asks", "notified", "undo", "asked")
    print(json.dumps({k: out.get(k) for k in keep if k in out}, ensure_ascii=False, indent=1, default=str))
    return 0 if out.get("status") not in ("extract_failed", "unreadable") else 1


if __name__ == "__main__":
    raise SystemExit(main())
