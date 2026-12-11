# -*- coding: utf-8 -*-
"""The single implementation of coordinator operations (backlog + dispatch queue). Capabilities backlog.* / queue.* /
dispatch.status and the system bot all call it, so the rules live in one place.
Queue source of truth = `dispatch.order_ids()` (order.txt, replacing the main session's q_runner.sh) + the drain switch;
no extra state.
User-facing text (list output, skip reasons, error messages relayed to the owner on Feishu) is Chinese by design."""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass

from ..dev import backlog as B
from ..dev import dispatch as D

PRIO_SHOW = 12              # max items listed per non-P0 group (a full list is too long to read)
TITLE_MAX = 46
# Never auto-dispatch: public exposure / vehicle control / spending money / needs the owner to log in or authorize
# (backlog-run-authorized: ask first). Keywords match Chinese item text.
RISKY_RE = re.compile(r"公网|暴露|NPM|nginx proxy|控车|Tesla|特斯拉|花钱|付费|购买|订阅|信用卡|登录授权|OAuth|授权登录|口令|connector", re.I)
FRONT = "front"            # queue_add after=front: insert at the head of the queue
GB_RE = re.compile(r"bl-[0-9a-f]{8}")


class CoordError(RuntimeError):
    """Failure before any side effect (bad params / state); the connector maps it to BeforeEffectError."""


class ReadbackError(CoordError):
    """Already written but read-back mismatched: outcome unknown; the connector does NOT map it to BeforeEffectError
    (executor records unknown; ⛔ no rerun)."""


_order_lock = D.order_lock     # the only order.txt mutex is dispatch's (set_order in the dispatch order CLI takes it too)


def risky_text(text: str) -> str:
    m = RISKY_RE.search(text or "")
    return m.group(0) if m else ""


def risky(it: B.Item) -> str:
    """Matched risk keyword (empty = OK to auto-dispatch). Looks only at title / acceptance / head of notes; decided in code."""
    return risky_text(" ".join([it.title, *it.acceptance, (it.notes or "")[:600]]))


def _short(s: str, n: int = TITLE_MAX) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[:n] + "…"


def list_items(bl, *, priority: str = "", status: str = "") -> dict:
    """Backlog grouped by priority with numbered items, so the owner can say "1、2、3 去派吧" (dispatch 1, 2, 3);
    -> {text, numbered: [id...], total}."""
    items = B.sort_active(bl.items())
    if status:
        items = [i for i in items if i.status == status]
    if priority:
        items = [i for i in items if i.priority == priority]
    out, numbered, n = [], [], 0
    for p in B.PRIORITIES:
        grp = [i for i in items if i.priority == p]
        if not grp:
            continue
        cap = len(grp) if p == "P0" else PRIO_SHOW
        out.append(f"【{p}】共 {len(grp)} 条")
        for it in grp[:cap]:
            n += 1
            numbered.append(it.id)
            out.append(f"{n}. {it.id} {it.status}{'·自动' if it.auto else ''} {_short(it.title)}")
        if len(grp) > cap:
            out.append(f"   …另有 {len(grp) - cap} 条没列")
    return {"text": "\n".join(out) or "没有在办的排期。", "numbered": numbered, "total": len(items)}


def _get(bl, item_id: str):
    item_id = (item_id or "").strip()
    if not GB_RE.fullmatch(item_id):
        raise CoordError(f"排期号形状不对:{item_id!r}(应为 bl-xxxxxxxx)")
    try:
        return bl.get(item_id)
    except B.BacklogError as e:
        raise CoordError(str(e)) from None


def show(bl, item_id: str) -> dict:
    it = _get(bl, item_id)
    return {"id": it.id, "title": it.title, "status": it.status, "priority": it.priority, "kind": it.kind,
            "expert": it.expert, "auto": it.auto, "acceptance": it.acceptance, "notes": (it.notes or "")[:1200],
            "evidence": (it.evidence or "")[:600], "log": [f"{e.get('at', '')[:16]} {e.get('text', '')[:100]}" for e in it.log[-6:]]}


def split_lines(s: str) -> list[str]:
    return [x.strip() for x in re.split(r"[\n;；]+", s or "") if x.strip()]


def add(bl, *, title: str, kind: str = "feature", priority: str = "P1", expert: str = "gideon-dev",
        acceptance: str = "", notes: str = "", auto: bool = False):
    title = (title or "").strip()
    if not title:
        raise CoordError("标题为空")
    try:
        return bl.add(title[:150], kind=kind or "feature", priority=priority or "P1", expert=expert or "gideon-dev",
                      acceptance=split_lines(acceptance), notes=notes, auto=auto)
    except B.BacklogError as e:
        raise CoordError(str(e)) from None


def transition(bl, item_id: str, verb: str, text: str):
    _get(bl, item_id)
    if verb not in ("note", "reopen", "drop"):
        raise CoordError(f"协调员只开放 note / reopen / drop,没有 {verb}")
    try:
        it = bl.transition(item_id, verb, text)
    except B.BacklogError as e:
        raise CoordError(str(e)) from None
    if verb == "reopen":                       # reopen = decided to redo -> clear the dispatch park marker so the queue can pick it
        if warn := D.release_if_reopen_landed(bl, it, text or "协调员 reopen"):
            print(warn, file=sys.stderr)
    return it


# ------------------------------------------------------------------ queue

def queue_status(bl) -> dict:
    ids = D.order_ids()
    rows = []
    for i in ids:
        try:
            it = bl.get(i)
            rows.append({"id": i, "status": it.status, "title": _short(it.title)})
        except B.BacklogError:
            rows.append({"id": i, "status": "?", "title": "(排期库里找不到)"})
    return {"order": rows, "paused": D.drained(), "running": D.running()}


@dataclass
class Enqueued:
    queued: list[str]
    skipped: dict[str, str]     # id -> why it was not enqueued


def queue_add(bl, ids: list[str], after: str = "") -> Enqueued:
    """Enqueue (at the end, or after `after`). done / dropped items are skipped; risky ones are not auto-dispatched (ask the
    owner first); non-auto items are set to auto first. Read-back: they must actually be in order.txt."""
    with _order_lock():
        return _queue_add_locked(bl, ids, after)


def _queue_add_locked(bl, ids: list[str], after: str) -> Enqueued:
    cur = D.order_ids()
    if after and after in ids:
        raise CoordError("插入的排期和「插在谁后面」不能是同一条")
    if after and after != FRONT and after not in cur:
        raise CoordError(f"{after} 不在队列里,没法插到它后面(先看 queue.status)")
    ok, skipped = [], {}
    for i in ids:
        try:
            it = _get(bl, i)
        except CoordError as e:
            skipped[i] = str(e)
            continue
        if it.status in ("done", "dropped"):
            skipped[i] = f"已经是 {it.status}"
        elif (w := risky(it)):
            skipped[i] = f"涉及「{w}」,要你先授权,没入队"
        else:
            ok.append(i)
    if ok:
        for i in ok:
            if not bl.get(i).auto:
                bl.transition(i, "auto", "协调员入队,可自动派")
        rest = [x for x in cur if x not in ok]
        pos = 0 if after == FRONT else (rest.index(after) + 1 if after else len(rest))
        D.set_order(rest[:pos] + ok + rest[pos:])
        missing = [i for i in ok if i not in D.order_ids()]
        if missing:
            raise ReadbackError(f"写了队列但读回没看到 {missing}")
    return Enqueued(ok, skipped)


def queue_pause(on: bool) -> dict:
    D.set_drain(on, "coord:Alex 让暂停自动派" if on else "")
    if D.drained() != on:
        raise ReadbackError("改了暂停开关但读回不对")
    return {"paused": D.drained()}


def dispatch_status(bl) -> dict:
    st = D.status()
    cur = st.get("current") or {}
    iid = cur.get("item") or ""
    title = ""
    if iid:
        try:
            title = _short(bl.get(iid).title)
        except B.BacklogError:
            pass
    return {"running": bool(st.get("running")), "paused": D.drained(), "current": iid, "current_title": title,
            "blocked": st.get("blocked", []), "queue_len": len(D.order_ids()),
            "recent": [f"{r.get('item', '')} {r.get('result', '')}" for r in (st.get("recent") or [])]}
