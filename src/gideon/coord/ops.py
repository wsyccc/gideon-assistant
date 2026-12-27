# -*- coding: utf-8 -*-
"""The single implementation of coordinator operations (backlog + dispatch queue). Capabilities backlog.* / queue.* /
dispatch.status and the system bot all call it, so the rules live in one place.
Queue source of truth = `dispatch.order_ids()` (order.txt, replacing the main session's q_runner.sh) + the drain switch;
no extra state.
User-facing text (list output, skip reasons, error messages relayed to the owner on Feishu) is Chinese by design."""
from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from ..dev import backlog as B
from ..dev import backlogdedup as DD
from ..dev import dispatch as D
from . import filing

PRIO_SHOW = 12              # max items listed per non-P0 group (a full list is too long to read)
TITLE_MAX = 46
SEARCH_SHOW = 20            # max items per backlog word search (full titles, ⛔ no truncation: duplicate checks need them)
SEARCH_DONE_DAYS = 14       # how many days "including recently done" looks back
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
    return risky_text(" ".join([it.title, *it.acceptance, (it.notes or "")[:600], DD.merged_notes(it)]))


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
        acceptance: str = "", notes: str = "", auto: bool = False, topic: str = "", distinct_from: str = "") -> filing.Filed:
    """Through the single filing entry (`filing.file`, dedup first). distinct_from = ids confirmed unrelated (⛔ do not merge into them)."""
    try:
        return filing.file(bl, title, kind=kind or "feature", priority=priority or "P1", expert=expert or "gideon-dev",
                           acceptance=split_lines(acceptance), notes=notes, auto=auto, topic=topic,
                           exclude=GB_RE.findall(distinct_from or ""), newer_wins=True)
    except B.BacklogError as e:
        raise CoordError(str(e)) from None


def search(bl, query: str, *, with_done: bool = False, now: datetime | None = None) -> dict:
    """Search active backlog items by keyword / id / thread id (optionally recently done) → {text, ids, total}; full titles."""
    if not DD.keywords(query):
        raise CoordError("要给关键词、单号或话题号")
    since = ((now or datetime.now(timezone.utc)) - timedelta(days=SEARCH_DONE_DAYS)).isoformat() if with_done else ""
    hits = DD.search(bl.items(), query, done_since=since)
    rows = [f"{it.id} {it.priority} {it.status}{'·自动' if it.auto else ''} {it.title}" for it in hits[:SEARCH_SHOW]]
    if len(hits) > SEARCH_SHOW:
        rows.append(f"…另有 {len(hits) - SEARCH_SHOW} 条,加个关键词缩小")
    scope = "在办" + (f"和最近 {SEARCH_DONE_DAYS} 天做完的" if with_done else "")
    if getattr(bl, "source", "") == "cache":
        rows.insert(0, "⚠ 排期库连不上,下面是本机缓存,可能不全")
    return {"text": "\n".join(rows) or f"{scope}排期里没搜到。", "ids": [it.id for it in hits[:SEARCH_SHOW]], "total": len(hits)}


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


# ------------------------------------------------------------------ forwarding to the dispatch machine
# Queue state (order.txt / drain / running) only counts on the dispatch machine; the capability runs_on server (gateway) while the dispatcher may be friday →
# a non-dispatch machine runs `dispatch coord <op>` there over ssh (`run_local` executes locally there, ⛔ no further forwarding).
# A failed read = CoordError (failed); a write whose transport fails / output is unreadable = ReadbackError (outcome unknown, executor records unknown, ⛔ no rerun).

_LOCAL = object()
WRITE_OPS = frozenset({"queue_add", "queue_pause"})


def _forwarded(op: str, **kw):
    """This machine is the dispatcher → _LOCAL (caller computes locally); otherwise forward and return the dispatcher's result."""
    from ..dev import dispatchhost as DH
    try:                       # dispatch state is in the DB: read / write it locally, ⛔ no forwarding
        if D.state_in_db():
            return _LOCAL
    except D.DS.StateDown as e:
        why = f"派活状态库连不上,{op} 没做:{e}"
        raise (ReadbackError(why) if op in WRITE_OPS else CoordError(why)) from None
    try:
        if not DH.forward_alias():
            return _LOCAL
        rc, out, _err = DH.forward(["dispatch", "coord", op, "--args", json.dumps(kw, ensure_ascii=False)])
        doc = json.loads(out.strip().splitlines()[-1]) if out.strip() else None     # parse stdout only
    except (DH.ForwardError, ValueError) as e:
        why = f"派活机 {D.dispatch_host()} 上的 {op} 没跑成:{e}"
        raise (ReadbackError(why + "(写操作结果不明,先看 queue.status)") if op in WRITE_OPS else CoordError(why)) from None
    if not isinstance(doc, dict) or "ok" not in doc:
        why = f"派活机 {D.dispatch_host()} 上的 {op} 输出读不懂(rc {rc})"
        raise ReadbackError(why) if op in WRITE_OPS else CoordError(why)
    if not doc["ok"]:
        raise (ReadbackError if doc.get("kind") == "readback" else CoordError)(str(doc.get("error") or "派活机那边失败"))
    return doc["result"]


def run_local(op: str, kw: dict) -> dict:
    """`dispatch coord <op>` executing on the dispatch machine (⛔ no further forwarding) → {ok, result} / {ok: False, kind, error}.
    This machine is not the dispatcher (the two configs disagree) → refuse: order / drain written here do not count, and read-back through the same path would falsely succeed
    (with dispatch state in the DB any machine's write counts, so no refusal)."""
    if op == "field_evidence":
        return _run_field_evidence(kw.get("ids"))
    try:
        in_db = D.state_in_db()
    except D.DS.StateDown as e:
        return {"ok": False, "kind": "readback" if op in WRITE_OPS else "coord", "error": f"派活状态库连不上:{e}"}
    if not in_db and D.server_gate():
        return {"ok": False, "kind": "coord", "error": f"转发到了非派活机(这台认的派活机是 {D.dispatch_host()}):两台的 machines.toml 不一致"}
    # build the backlog DB handle only for ops that need it (order_ids / paused just read files and must be readable with the DB down); every production machine uses the same NAS DB
    fns = {
        "queue_status": lambda: _queue_status_local(B.Backlog()),
        "queue_add": lambda: _queue_add_local(B.Backlog(), list(kw.get("ids") or []), str(kw.get("after") or ""),
                                              only_open=bool(kw.get("only_open"))).__dict__,
        "queue_pause": lambda: _queue_pause_local(bool(kw.get("on"))),
        "dispatch_status": lambda: _dispatch_status_local(B.Backlog()),
        "order_ids": lambda: D.order_ids(),
        "paused": lambda: D.drained(),
    }
    if op not in fns:
        return {"ok": False, "kind": "coord", "error": f"没有这个协调操作:{op}"}
    try:
        return {"ok": True, "result": fns[op]()}
    except ReadbackError as e:
        return {"ok": False, "kind": "readback", "error": str(e)}
    except (CoordError, B.BacklogError) as e:          # no such item / DB unreachable: definitely not written
        return {"ok": False, "kind": "coord", "error": str(e)}
    except Exception as e:                             # otherwise unclear whether written: still return JSON, caller treats as unknown
        return {"ok": False, "kind": "readback", "error": f"{type(e).__name__}: {e}"}


def _run_field_evidence(ids) -> dict:
    """On the dispatch machine, collect the field evidence a "why" analysis needs (logs are in this machine's state dir). Read-only: with the state / backlog DB broken, file logs are still read
    (each unreadable section says so itself); but if this is really not the dispatcher → refuse, ⛔ never pass off this machine's old logs as the scene. Only well-formed ids accepted."""
    from . import analyze as AN
    try:
        if D.server_gate():                   # logs are files on the dispatch machine: only it counts, DB state or not
            return {"ok": False, "kind": "coord", "error": "转发到了非派活机,日志不在这台"}
        try:
            bl = B.Backlog()
        except Exception:                     # broken backlog DB config: detail section says unreadable, log section still comes out
            bl = None
        wanted = [i for i in map(str, list(ids or [])) if GB_RE.fullmatch(i)]
        return {"ok": True, "result": AN.local_evidence(wanted, bl, D.state_dir())}
    except Exception as e:                    # deliberately broad catch — still return JSON, caller writes unreadable
        return {"ok": False, "kind": "coord", "error": type(e).__name__}


def order_ids() -> list[str]:
    """The human-set order on the dispatch machine (used for connector read-back)."""
    r = _forwarded("order_ids")
    return D.order_ids() if r is _LOCAL else list(r)


def paused() -> bool:
    r = _forwarded("paused")
    return D.drained() if r is _LOCAL else bool(r)


# ------------------------------------------------------------------ queue

def queue_status(bl) -> dict:
    r = _forwarded("queue_status")
    return _queue_status_local(bl) if r is _LOCAL else r


def _queue_status_local(bl) -> dict:
    ids = D.order_ids()
    rows = []
    for i in ids:
        try:
            it = bl.get(i)
            rows.append({"id": i, "status": it.status, "title": _short(it.title)})
        except B.BacklogError:
            rows.append({"id": i, "status": "?", "title": "(排期库里找不到)"})
    return {"order": rows, "paused": D.drained(), "running": D.dispatching()}


@dataclass
class Enqueued:
    queued: list[str]
    skipped: dict[str, str]     # id -> why it was not enqueued


def queue_add(bl, ids: list[str], after: str = "", *, only_open: bool = False) -> Enqueued:
    """Enqueue (at the end, or after `after`). done / dropped items are skipped; risky ones are not auto-dispatched (ask the
    owner first); non-auto items are set to auto first. Read-back: they must actually be in order.txt.
    only_open = accept only items still open right now (used by "do" on a decision card): status is read inside the queue lock, ones turned blocked / doing after the card was sent are not queued."""
    r = _forwarded("queue_add", ids=list(ids), after=after, **({"only_open": True} if only_open else {}))
    if r is _LOCAL:
        return _queue_add_local(bl, ids, after, only_open=only_open)
    return Enqueued(list(r["queued"]), dict(r["skipped"]))


def _queue_add_local(bl, ids: list[str], after: str = "", *, only_open: bool = False) -> Enqueued:
    with _order_lock():
        return _queue_add_locked(bl, ids, after, only_open)


def _queue_add_locked(bl, ids: list[str], after: str, only_open: bool = False) -> Enqueued:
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
        elif only_open and it.status != "open":
            skipped[i] = f"现在是 {it.status},不是 open(派活器只挑 open)"
        elif (w := risky(it)):
            skipped[i] = f"涉及「{w}」,要你先授权,没入队"
        else:
            ok.append(i)
    if ok:
        rest = [x for x in cur if x not in ok]
        pos = 0 if after == FRONT else (rest.index(after) + 1 if after else len(rest))
        try:
            D.set_order(rest[:pos] + ok + rest[pos:])
        except D.OrderConflict as e:          # another machine changed the queue after this read: definitely not written (auto untouched too)
            raise CoordError(str(e)) from None
        for i in ok:                          # queue first, then set auto: queued items dispatch regardless of auto; the reverse would leave "dispatchable but not queued"
            if not bl.get(i).auto:
                bl.transition(i, "auto", "协调员入队,可自动派")
        missing = [i for i in ok if i not in D.order_ids()]
        if missing:
            raise ReadbackError(f"写了队列但读回没看到 {missing}")
    return Enqueued(ok, skipped)


def queue_pause(on: bool) -> dict:
    r = _forwarded("queue_pause", on=on)
    return _queue_pause_local(on) if r is _LOCAL else r


def _queue_pause_local(on: bool) -> dict:
    D.set_drain(on, "coord:Alex 让暂停自动派" if on else "")
    if D.drained() != on:
        raise ReadbackError("改了暂停开关但读回不对")
    return {"paused": D.drained()}


def dispatch_status(bl) -> dict:
    r = _forwarded("dispatch_status")
    return _dispatch_status_local(bl) if r is _LOCAL else r


def _dispatch_status_local(bl) -> dict:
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
