# -*- coding: utf-8 -*-
"""The two "wait for Alex's tap" sections of the course-change subgraph: both use the generic decision node `gideon.decidegraph` (record -> send -> wait -> recheck ->
mark -> execute -> finish / again), threads in the NAS PG checkpoints. Spec: docs/design/course-change.md.

- `course-ask:<id>` (button key coursechg, "按卡上改日历 / 不改"): vague ("可能 / 待定", quote / date unverifiable) but writable, or auto write failed.
    id = hash of the dedup keys of this batch: several sources saying the same change -> one thread, no extra card. The calendar is re-read before executing: all done -> not executed (closed).
- `course-undo:<id>` (button key courseundo, "撤销"): after-the-fact card of an automatic write. id = hash of the batch's request_ids. The calendar is re-read first; only writes still
    looking as we wrote them are undone (hand-edited ones are left); past `[notify].undo_days` -> not executed. Undo: a cancellation -> re-add a single event at that time; a move -> move back;
    a creation -> delete. request_id = `course-undo:<original request_id>` (`:n` on the n-th tap), read back by the executor.
- Button callback: feishu-bot's card callback forwards to `handle_action` (Alex only; synchronous check for the toast, job claims via run_thread(resume, interrupt_id)).
"""
from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from gideon import decidegraph as DG

from services.course_change import core as K

log = logging.getLogger(__name__)

ASK_FLOW, UNDO_FLOW = "course-ask", "course-undo"
ASK_KEY, UNDO_KEY = "coursechg", "courseundo"
# : button table (labels and logic only here)
ASK_CHOICES = (DG.Choice("apply", "按卡上改日历", "primary"), DG.Choice("skip", "不改"))
UNDO_CHOICES = (DG.Choice("undo", "撤销", "danger"),)
UNDO_DAYS = 14
MD_CHUNK = 1500
# : checkpoint factory: None = NAS PG (production); tests inject in-memory
CHECKPOINTS: Callable | None = None


def checkpoints(flow: str):
    return (CHECKPOINTS or DG.default_checkpoints)(flow)


def _h(obj) -> str:
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:10]


def ops_of(batch: dict) -> list[dict]:
    return list(batch.get("ops") or []) or [op for it in batch.get("items") or [] for op in it.get("ops") or []]


def ask_id(batch: dict) -> str:
    """Same batch of write plan (dedup key + deciding params: date / time / duration) = same card: several sources don't re-send (notes / location differences don't count);
    a different content (moved to another time) = another card."""
    return "ca-" + _h(sorted(f"{op['key']}:{_h(_deciding(op['params']))}" for op in ops_of(batch)))   # all strings: several variants of one key still sort


def _deciding(params: dict) -> dict:
    return {k: v for k, v in params.items() if k not in ("notes", "location", "title")}


def ok_rid(op: dict) -> str:
    """request_id of an approved write: carries a parameter fingerprint, so if the same class was auto-changed first / another card moved it elsewhere, the executor doesn't reject this forever as "another request"."""
    return f"{op['rid']}:ok:{_h(op['params'])[:8]}"


def op_day(op: dict) -> date:
    """The day this write lands on (for a move, the new day)."""
    return date.fromisoformat(op.get("new_day") or op["day"])


def undo_id(batch: dict) -> str:
    return "cu-" + _h(sorted(op["rid"] for op in ops_of(batch)))


def version_of(batch: dict) -> str:
    return _h([[op["rid"], op["params"]] for op in ops_of(batch)])


class State(DG.DecideState, total=False):
    batch: dict          # ask:{items, source, category, day};undo:{ops, source, category, day}


# ---------------------------------------------------------------- cards

def _chunks(text: str) -> list[str]:
    out, cur = [], ""
    lines = [ln[i:i + MD_CHUNK] for ln in (text or "").split("\n") for i in range(0, max(len(ln), 1), MD_CHUNK)]
    for ln in lines:                                # split over-long single lines too (Feishu caps one markdown block)
        if cur and len(cur) + 1 + len(ln) > MD_CHUNK:
            out.append(cur)
            cur = ""
        cur = f"{cur}\n{ln}" if cur else ln
    return [c for c in [*out, cur] if c.strip()] or [" "]


def _card(title: str, text: str, tail: list[dict], color: str) -> dict:
    return {"config": {"wide_screen_mode": True, "update_multi": True},
            "header": {"title": {"tag": "plain_text", "content": title}, "template": color},
            "elements": [{"tag": "markdown", "content": c} for c in _chunks(text)] + tail}


def body(mode: str, s: dict) -> str:
    b = s.get("batch") or {}
    if mode == UNDO_FLOW:
        lines = [f"- {op['what']} —— {op.get('done', '')}" for op in ops_of(b)]
        return (f"已按通知自动改了家庭日历(来源:{b.get('source', '')}):\n" + "\n".join(lines)
                + f"\n\n不对就点「{UNDO_CHOICES[0].label}」({UNDO_DAYS} 天内有效;有人已手改过的那条不会动)。")
    lines = []
    for it in b.get("items") or []:
        for op in it.get("ops") or []:
            lines.append(f"- {op['what']}(没自动改:{it.get('reason', '')})")
    return (f"这条课程通知我拿不准,没自动改日历(来源:{b.get('source', '')}):\n" + "\n".join(lines)
            + f"\n\n点「{ASK_CHOICES[0].label}」我就照上面改(执行前会再核一遍日历);不用改点「{ASK_CHOICES[1].label}」。")


def result_text(mode: str, s: dict) -> str:
    st, detail, choice = s.get("status", ""), s.get("detail") or "", s.get("choice", "")
    if mode == ASK_FLOW and choice == "skip" and st == "succeeded":
        return "好的,这条不改日历。"
    if st == "succeeded":
        return ("已撤销:" if mode == UNDO_FLOW else "已按卡上改好家庭日历(读回核过):") + detail
    if st in ("stale", "skipped"):
        return f"这次没执行:{detail}"
    return f"结果不明({detail[:160]}),⛔ 别再点,我核对后告诉你。"


@dataclass
class CardHooks:
    """Hooks shared by both threads; mode = ASK_FLOW / UNDO_FLOW. All external actions are injected (production: `real_hooks`)."""
    mode: str
    read_events: Callable[[date, int], list | None]
    run_cap: Callable[[str, dict, str], dict]          # write via the executor: (capability, params, request_id) -> {status, message, replayed}
    push: Callable[[str, str, str, str], str] | None = None
    sys_fs: Any = None
    target: tuple | None = None
    patcher: Callable | None = None
    today: date = field(default_factory=lambda: datetime.now(ZoneInfo("America/Vancouver")).date())
    undo_days: int = UNDO_DAYS

    @property
    def flow(self) -> str:
        return self.mode

    @property
    def button_key(self) -> str:
        return UNDO_KEY if self.mode == UNDO_FLOW else ASK_KEY

    @property
    def choices(self) -> tuple:
        return UNDO_CHOICES if self.mode == UNDO_FLOW else ASK_CHOICES

    def card(self, s: dict, buttons: list[dict], note: str) -> dict:
        tail = ([{"tag": "markdown", "content": note[:MD_CHUNK]}] if note else []) + [{"tag": "action", "actions": buttons}]
        title = "课程变动:已自动改日历" if self.mode == UNDO_FLOW else "课程变动:要你定"
        return _card(title, body(self.mode, s), tail, "blue" if self.mode == UNDO_FLOW else "orange")

    def result_card(self, s: dict) -> dict:
        ok = s.get("status") == "succeeded"
        title = "课程变动:已自动改日历" if self.mode == UNDO_FLOW else "课程变动:要你定"
        return _card(title, body(self.mode, s), [{"tag": "markdown", "content": f"**{'✅ ' if ok else '⚠️ '}{result_text(self.mode, s)}**"}],
                     "green" if ok else "yellow")

    def send(self, s: dict, card: dict) -> str:
        if self.sys_fs is None or not self.target:
            raise DG.SendRejected("no system bot / recipient, card not sent")
        r = self.sys_fs.send_card(self.target[0], card, key=f"{self.mode}:{s['ask']}", id_type=self.target[1])
        return (r or {}).get("message_id") or ""

    def patch(self, message_id: str, card: dict) -> None:
        if self.patcher is not None:
            if self.patcher(message_id, card) is False:
                raise RuntimeError("card update failed")
            return
        system_fs().update_card(message_id, card)

    def _events(self, ops: list[dict]) -> list | None:
        days = [date.fromisoformat(d) for op in ops for d in (op["day"], op.get("new_day")) if d]   # a move to another day: read the new day too
        win = K.read_window(days, 1)
        if win is None:
            return []
        out, seen, (start, days) = [], set(), win
        while days > 0:
            got = self.read_events(start, min(62, days))
            if got is None:
                return None
            for e in got:                           # keep one copy of entries spanning chunks (as the main graph's _read)
                k = (e.get("uid"), e.get("start"), e.get("recurrence_id"))
                if k not in seen:
                    seen.add(k)
                    out.append(e)
            start, days = start + timedelta(days=min(62, days)), days - min(62, days)
        return out

    def _todo(self, s: dict, events: list) -> list[dict]:
        """Undo: the writes still as we left them; approval: the ones where the calendar doesn't yet match the card."""
        ops = ops_of(s.get("batch") or {})
        if self.mode == UNDO_FLOW:
            return [op for op in ops if K.in_place(op, events)]
        return [op for op in ops if op_day(op) >= self.today and not K.in_place(op, events) and (op["kind"] == "add" or any(
            str(e.get("uid") or "") == op["uid"] and K.occurrence_of(e) == op.get("occurrence") for e in events))]

    def recheck(self, s: dict) -> tuple[str, str]:
        b = s.get("batch") or {}
        if self.mode == UNDO_FLOW and b.get("day") and self.today > date.fromisoformat(b["day"]) + timedelta(days=self.undo_days):
            return "closed", f"撤销按钮已过 {self.undo_days} 天,没执行(要改请直接改日历)"
        if self.mode == ASK_FLOW and s.get("choice") == "skip":
            return "ok", ""
        events = self._events(ops_of(b))
        if events is None:
            return "unreadable", "家庭日历读不了"
        if not self._todo(s, events):
            return "closed", ("日历已经不是自动改的样子了(有人改过),没撤销" if self.mode == UNDO_FLOW
                              else "家庭日历已经是卡上那样了 / 那天已经过去了,不用再改")
        return "ok", ""

    def execute(self, s: dict) -> tuple[str, str]:
        if self.mode == ASK_FLOW and s.get("choice") == "skip":
            return "succeeded", ""
        events = self._events(ops_of(s.get("batch") or {}))
        if events is None:              # unreadable = can't tell which writes are unchanged: ⛔ don't write / undo all, back to pending for another tap
            return "failed", "家庭日历读不了,这次没执行"
        todo = self._todo(s, events)
        n = int(s.get("attempts") or 1)
        sts, done, bad = [], [], []
        for op in todo:
            if self.mode == UNDO_FLOW:
                cap, params, rid = op["undo"]["cap"], op["undo"]["params"], f"course-undo:{op['rid']}"
            else:
                cap, params, rid = op["cap"], op["params"], ok_rid(op)
            r = self._run(cap, params, rid + (f":{n}" if n > 1 else ""))
            sts.append(r["status"])
            (done if r["status"] == "succeeded" else bad).append(f"{op['what']}{'' if r['status'] == 'succeeded' else '(' + r['status'] + ')'}")
        return self._settle(s, sts, done, bad)

    def _run(self, cap: str, params: dict, rid: str) -> dict:
        try:
            r = self.run_cap(cap, params, rid)
        except Exception as e:  # broad catch on purpose: executor raised, unknown whether done
            return {"status": "unknown", "message": type(e).__name__}
        st = str(r.get("status") or "unknown")
        return {**r, "status": "rejected" if st in ("needs_clarification",) else st}

    def _settle(self, s: dict, sts: list[str], done: list[str], bad: list[str]) -> tuple[str, str]:
        if not sts:
            return "skipped", "日历已经不用改了"
        if any(x in ("unknown", "running") for x in sts):
            return "unknown", ";".join(done + bad)[:300]
        if not done:
            return "failed", ";".join(bad)[:300]
        detail = ";".join(done) + (f";没成:{';'.join(bad)}(请手动看一眼)" if bad else "")
        if self.push is not None:
            b = s.get("batch") or {}
            head = "课程变动:已撤销自动改的日历" if self.mode == UNDO_FLOW else "课程变动:Alex 确认后已改家庭日历"
            try:
                self.push(head, f"来源:{b.get('source', '')}\n" + "\n".join(f"- {x}" for x in done), b.get("category") or "gmail.course",
                          f"{self.mode}-done:{s.get('ask')}")
            except Exception:  # broad catch on purpose: a failed notice doesn't change the verdict
                pass
        return "succeeded", detail[:300]


# ---------------------------------------------------------------- threads

def build(hooks: CardHooks, cp: Any) -> Any:
    from gideon.adapters import flowgraph as FG
    d = DG.Decide(hooks)
    return FG.build(State, d.nodes(), entry="record", edges=d.edges(FG.END), branches=d.branches(FG.END),
                    checkpointer=cp, name=hooks.mode)


def start(hooks: CardHooks, batch: dict) -> dict:
    """Start a thread: send the card and stop at wait. A thread with this id already exists (other source / earlier round) -> run_thread returns it as is, ⛔ no second send;
    one never sent (rejected) is dropped and restarted. -> {ask, state, sent, message_id}."""
    from gideon.adapters import flowgraph as FG
    ask = undo_id(batch) if hooks.mode == UNDO_FLOW else ask_id(batch)
    with checkpoints(hooks.mode) as cp:
        app = build(hooks, cp)
        snap, cur = DG.peek(app, hooks.mode, ask)
        if snap.created_at is not None and not snap.next and cur.get("state") == "rejected":
            DG.drop_thread(cp, hooks.mode, ask)
        r = FG.run_thread(app, hooks.mode, ask, {"ask": ask, "batch": batch, "version": version_of(batch)})
        v = r.values
        if v.get("state") == "rejected":
            DG.drop_thread(cp, hooks.mode, ask)     # not sent: drop the thread, next round restarts with the same id
    return {"ask": ask, "state": v.get("state", ""), "sent": v.get("sent", ""), "message_id": v.get("message_id", ""), "new": r.ran}


def system_fs() -> Any:
    """The "Gideon system" bot client (it sends / edits the card; button callbacks accept Alex only)."""
    from gideon import notifycat
    from gideon.connectors.feishu import Feishu, load_secret
    b = notifycat.load().bots["system"]
    return Feishu(app_id=b.app_id, secret_fn=lambda: load_secret(b.secret_name))


def alex_target() -> tuple[str, str]:
    """Alex's receive id under the system bot (union_id first; same rule as gapwatch.alex_target, ⛔ no guessing)."""
    from gideon import notifycat
    b = notifycat.load().bots["system"]
    if b.alex_union_id:
        return b.alex_union_id, "union_id"
    if b.alex_open_id:
        return b.alex_open_id, "open_id"
    raise DG.SendRejected("no receive id for Alex registered for the system bot")


def real_hooks(mode: str, *, run_cap: Callable | None = None, patcher: Callable | None = None, sender: bool = True) -> CardHooks:
    from services.course_change import flow as F
    conf = F.load_conf()
    return CardHooks(mode=mode, read_events=F.read_events_real, run_cap=run_cap or F.execute_real, push=F.push_real,
                     sys_fs=system_fs() if sender else None, target=alex_target() if sender else None, patcher=patcher,
                     undo_days=int((conf.get("notify") or {}).get("undo_days", UNDO_DAYS)))


def start_undo_real(batch: dict) -> dict:
    return start(real_hooks(UNDO_FLOW), batch)


def start_ask_real(batch: dict) -> dict:
    return start(real_hooks(ASK_FLOW), batch)


# ---------------------------------------------------------------- button tap (forwarded by feishu-bot's card callback)

def _toast(kind: str, text: str) -> dict:
    return {"toast": {"type": kind, "content": text}}


TOASTS = {"bad": ("warning", "不认识的按钮"), "legacy": ("warning", "这张卡是旧版的,已失效"),
          "missing": ("warning", "这张卡对应的单子找不到了,没执行"), "mismatch": ("warning", "这张卡对应的单子找不到了,没执行"),
          "dup-event": ("info", "这次点击已经处理过了")}


def mode_of(value: dict) -> str:
    return UNDO_FLOW if value.get(UNDO_KEY) else (ASK_FLOW if value.get(ASK_KEY) else "")


def handle_action(value: dict, *, is_owner: bool, message_id: str, patch=None, event_id: str = "", run=None, hooks: CardHooks | None = None):
    """Button callback -> (callback response, job or None). Alex only; only a synchronous snapshot read for the toast (within 3 s), job claims via run_thread(resume, interrupt_id).
    run = the executor call given by the bot (capability, params, request_id) -> Outcome (as Alex); hooks are injected by tests."""
    mode = mode_of(value)
    if not mode:
        return _toast(*TOASTS["bad"]), None
    if not is_owner:
        return _toast("error", "无权限:只有 Alex 能改 / 撤销课程日历"), None

    def run_cap(cap, params, rid):
        out = run(cap, params, rid)
        rec = getattr(out, "receipt", None)
        return {"status": out.status, "message": str(getattr(out, "message", ""))[:300], "replayed": bool(getattr(rec, "replayed", False))}
    try:
        h = hooks or real_hooks(mode, run_cap=run_cap if run is not None else None, patcher=patch, sender=False)
    except Exception as e:  # broad catch on purpose: config unreadable: toast, ⛔ no exception into the bot callback layer
        return _toast("error", f"配置读不了({type(e).__name__}),这次没执行"), None
    ask = str(value.get(h.button_key) or "")
    if value.get("choice") not in {c.key for c in h.choices}:
        return _toast(*TOASTS["bad"]), None
    try:
        with checkpoints(mode) as cp:
            c = DG.judge_click(h, build(h, cp), value, message_id=message_id, event_id=event_id)
    except Exception as e:  # broad catch on purpose: DB unreachable: not executed this time
        return _toast("error", f"单子读不了({type(e).__name__}),这次没执行"), None
    if c.verdict in TOASTS:
        return _toast(*TOASTS[c.verdict]), None
    if c.verdict == "error":
        return _toast("error", f"单子读不了({c.values.get('error')}),这次没执行"), None
    if c.verdict == "handled":
        return _toast("info", f"已经处理过了({DG.label_of(h, c.values.get('choice', '')) or c.values.get('state', '')})"), None

    def job() -> None:
        try:
            with checkpoints(mode) as cp:
                DG.resume(h, build(h, cp), ask, c, value, message_id=message_id, event_id=event_id)
        except Exception as e:  # broad catch on purpose: background thread: log; card unchanged, Alex can tap again
            log.warning("course change %s %s handling failed:%s: %s", mode, ask, type(e).__name__, str(e)[:200])
    if c.verdict == "continue" and not c.values.get("choice"):
        return _toast("info", "卡片还在发送收尾,这次没执行;过几秒再点一次"), job
    if c.verdict == "continue":
        return _toast("info", f"上次点的「{DG.label_of(h, c.values['choice'])}」还没落结果,接着处理…"), job
    return _toast("info", f"正在{DG.label_of(h, value['choice'])}…"), job
