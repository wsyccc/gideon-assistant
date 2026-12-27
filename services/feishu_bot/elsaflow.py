# -*- coding: utf-8 -*-
"""Two graphs for "find the root cause + file a backlog item" in Elsa notification threads (manual docs/design/elsa-investigate-flow.md).

- `elsa-investigate`: gather material → local tier → [accepted / cloud investigation] → superseded check → evidence gate → reply / file.
- `elsa-file` (`elsainv.file_backlog`): look up old records → [exists / hand over / note / create] → risk gate → enqueue / create only → record.

Rules and wording are in `elsainv`; this only decides the path. **No checkpointer** (`FG.invoke_detached`, not inherited when nested): done when the message is done, cross-round state lives only in `elsa_inv.json` + the backlog store;
writes go through the executor with request ids pinned to the thread root, a process death is replayed when the thread is asked again, ⛔ never resumed mid-graph.
Items needing authorisation are refused by queue.add anyway, so the risk gate is a "create but do not enqueue" branch, not an interrupt waiting for a decision.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, TypedDict

from feishu_bot import elsainv as EI
from feishu_bot import sysagent as SA
from feishu_bot import sysbot
from gideon.adapters import flowgraph as FG
from gideon.coord import filing

INVESTIGATE, FILING = "elsa-investigate", "elsa-file"


# ---------------------------------------------------------------- investigate

@dataclass
class Inquiry:
    ctx: dict
    question: str
    root: str
    thread_text: str
    reg: Any
    read_fn: Any
    ex: Any
    kind: str
    sender: str
    bl: Any
    shared: Path
    run: Callable
    investigate: Callable
    root_dirs: tuple | None = None
    services: Any = None
    now: Any = None
    home: Path | None = None
    ack: Callable | None = None
    cancelled: Callable | None = None
    allow_backlog: bool = True


class Probe(TypedDict, total=False):
    q: Any
    src: Any
    base_dirs: Any
    dirs: Any
    deny: Any
    cands: list
    material: str
    used: list
    logs: list
    answer: Any
    why: str
    void: bool
    gate: str
    reply: Any          # None = superseded (the caller says nothing)


def gather(s: Probe) -> dict:
    q: Inquiry = s["q"]
    if q.ack:                              # the cloud tier may take minutes: acknowledge first
        q.ack()
    src = EI.sources(q.ctx, services=q.services, home=q.home)
    base_dirs = q.root_dirs if q.root_dirs is not None else SA.roots(q.ctx, home=q.home)
    dirs, deny = SA.secret_files(base_dirs)
    cands = EI.candidates(q.bl, q.ctx, q.root, q.now)
    mat, used = EI.material(src, q.ctx, dirs, deny)
    logs = [p for p in src.logs if EI.readable(p, dirs, deny)]     # require only source logs that can be read (not unreadable / secret-blocked ones)
    return {"src": src, "base_dirs": base_dirs, "dirs": dirs, "deny": deny, "cands": cands, "material": mat, "used": used, "logs": logs}


def local_tier(s: Probe) -> dict:
    q: Inquiry = s["q"]
    chk = SA.checker(q.ctx, s["dirs"], s["deny"])
    prompt = EI.QWEN_PROMPT.format(ctx=sysbot.ctx_block(q.ctx)[:6000], thread=q.thread_text[:6000], question=q.question[:600],
                                   material=s["material"], cands=EI.cands_text(s["cands"]))
    ans, why = EI.qwen_tier(prompt, chk, q.run, s["src"].reads, q.read_fn, s["logs"])
    return {"answer": ans, "why": why}


def route_local(s: Probe) -> str:
    return "escalate" if s["answer"] is None else "qualified"


def cloud_tier(s: Probe) -> dict:
    q: Inquiry = s["q"]
    ctx_text = (sysbot.ctx_block(q.ctx) + f"\n\n【预选来源】\n{s['src'].text()}\n\n【已有的相关排期】\n{EI.cands_text(s['cands'])}"
                + EI.EXTRA_RULE)
    tried = f"\n【前一档(本地模型,只看了系统预读的 {len(s['used'])} 份材料)不合格】{s['why'][:1800]}\n"
    ans = q.investigate(q.ctx, ctx_text, q.thread_text, q.question, reg=q.reg, read_fn=q.read_fn, root_dirs=s["base_dirs"],
                        tried=tried, persona=EI.PERSONA, extra_keys=EI.EXTRA_KEYS)
    return {"answer": ans}


def void_check(s: Probe) -> dict:
    """Investigation takes minutes: a newer message in the thread meanwhile → this one is void, ⛔ no backlog writes."""
    q: Inquiry = s["q"]
    return {"void": bool(q.cancelled and q.cancelled()), "reply": None}


def route_void(s: Probe) -> str:
    if s["void"]:
        return "superseded"
    return "no_answer" if s["answer"] is None else "answered"


def tell_honest(s: Probe) -> dict:
    return {"reply": EI.honest(s["used"], s["cands"])}


def evidence_gate(s: Probe) -> dict:
    q: Inquiry = s["q"]
    if not q.allow_backlog:
        return {"gate": "read_only"}
    return {"gate": "fileable" if EI.has_log_evidence(s["answer"].evidence, s["logs"]) else "no_log"}


def route_evidence(s: Probe) -> str:
    return s["gate"]


def _without_fix(s: Probe, said: str) -> str:
    q: Inquiry = s["q"]
    ans: SA.Answer = s["answer"]
    return EI.render(SA.Answer(**{**ans.__dict__, "action": "none"}), said, EI.refs(ans.evidence, q.home))


def reply_readonly(s: Probe) -> dict:
    return {"reply": _without_fix(s, "只读调查完成，没有登记排期。")}


def reply_no_log(s: Probe) -> dict:
    return {"reply": _without_fix(s, "证据里没有这条通知来源日志的原句,先不建排期,再说一次「研究一下根因」我重查")}


def _lookup(bl) -> Callable:
    def one(item_id: str):
        return next((it for it in bl.items() if it.id == item_id), None)
    return one


def file_ticket(s: Probe) -> dict:
    q: Inquiry = s["q"]
    ans: SA.Answer = s["answer"]
    _, said = EI.file_backlog(ans, root=q.root, question=q.question, ctx=q.ctx, cands=s["cands"], ex=q.ex, kind=q.kind, sender=q.sender,
                              shared=q.shared, lookup=_lookup(q.bl))
    return {"reply": EI.render(ans, said, EI.refs(ans.evidence, q.home))}


@lru_cache(maxsize=1)
def investigate_app():
    nodes = {f.__name__: f for f in (gather, local_tier, cloud_tier, void_check, tell_honest, evidence_gate, reply_readonly,
                                     reply_no_log, file_ticket)}
    return FG.build(
        Probe, nodes, entry="gather",
        edges=[("gather", "local_tier"), ("cloud_tier", "void_check"),
               *[(n, FG.END) for n in ("tell_honest", "reply_readonly", "reply_no_log", "file_ticket")]],
        branches={"local_tier": (route_local, {"qualified": "void_check", "escalate": "cloud_tier"}),
                  "void_check": (route_void, {"superseded": FG.END, "no_answer": "tell_honest", "answered": "evidence_gate"}),
                  "evidence_gate": (route_evidence, {"read_only": "reply_readonly", "no_log": "reply_no_log", "fileable": "file_ticket"})},
        name=INVESTIGATE)


def inquire(q: Inquiry) -> str | None:
    return FG.invoke_detached(investigate_app(), {"q": q}).get("reply")


# ---------------------------------------------------------------- file the item

@dataclass
class Case:
    ans: Any
    root: str
    question: str
    ctx: dict
    cands: list
    ex: Any
    kind: str
    sender: str
    shared: Path
    lookup: Callable | None = None


class Ledger(TypedDict, total=False):
    c: Any
    rec: dict                 # this thread's record (without tries / gen)
    tries: dict               # step → failure count (retrying failed with a new id relies on it)
    gen: int                  # generation: the thread's item was done and broke again = a new generation of request ids
    title: str
    acc: str
    notes: str
    found: str                # unsure / requeue / recorded / match, then note / add / nothing
    old: Any                  # the item the existing record points to; on the note path = the item carrying this thread's mark
    target: Any               # which item to annotate
    mode: str                 # requeue (hand over the old item) / item (note or create now) / empty = hand-over aborted
    risk_item: Any            # which old item's text the risk gate must also read
    risk: str
    step: str                 # after note / create: gate / record
    out: Any                  # executor result (this note / create)
    op: str
    iid: str
    said: str
    queued: str               # the enqueue half-sentence (plain words)
    q: str                    # enqueue record status ok / failed / unknown / risky
    result: tuple             # (item id, one plain sentence)


def _key(gen: int, op: str, target: str = "") -> str:
    return f"{gen}:{op}:{target}"


def _rid(s: Ledger, op: str, target: str = "") -> str:
    """Request id = thread root + generation + step + failure count: failed retries with a new id, unknown keeps the old one (the executor only replays, ⛔ no rerun)."""
    return EI._rid(s["c"].root, op, f"{target}#{s['gen']}#{s['tries'].get(_key(s['gen'], op, target), 0)}")


def _settled(tries: dict, gen: int, op: str, target: str, out) -> dict:
    if out.status not in EI.RETRYABLE:
        return tries
    k = _key(gen, op, target)
    return {**tries, k: tries.get(k, 0) + 1}


def _save(s: Ledger, **kw) -> None:
    c: Case = s["c"]
    with sysbot.txn(c.shared, EI.FILE) as d:
        d[c.root] = {**{k: v for k, v in s["rec"].items() if k not in ("tries", "gen")}, **kw, "tries": s["tries"], "gen": s["gen"]}


def _risk(s: Ledger, it=None) -> str:
    """Risk words before handing to the dispatcher: this title + acceptance + the whole note (scan all: long context can push risk words in fix_note past the first 600 chars),
    plus the title / acceptance / notes of the related old item — looking only at the old one misses authorisation / spending requirements added this time."""
    from gideon.coord import ops
    old_txt = [it.title, *getattr(it, "acceptance", ()), it.notes or ""] if it is not None else []
    return ops.risky_text(" ".join([s["title"], s["acc"], s["notes"], *old_txt]))


def _read_one(c: Case, item_id: str):
    try:
        return c.lookup(item_id) if c.lookup else None
    except Exception:                    # old item's full text unreadable → risk / status cannot be judged: ⛔ dispatch
        return None


def find_record(s: Ledger) -> dict:
    c: Case = s["c"]
    rec = dict(EI._rec(c.shared).get(c.root) or {})
    tries = {k: int(v) for k, v in (rec.get("tries") or {}).items()}
    gen = int(rec.get("gen", 0))
    out: dict = {"rec": rec, "tries": tries, "gen": gen, "notes": EI._notes(c.ans, c.root, c.question, c.ctx),
                 "title": sysbot.short(str(c.ans.extra.get("backlog_title") or c.ans.conclusion), 140),
                 "acc": str(c.ans.extra.get("acceptance") or "") or "Identify and fix the root cause with a regression test; verify on the host where it actually runs that the issue is gone",
                 "found": "match"}
    if rec.get("status") == "unknown" and not rec.get("id"):
        return {**out, "found": "unsure"}
    if rec.get("id"):
        old = next((it for it in c.cands if it.id == rec["id"]), None)
        recurred = c.ans.action == "fix" and old is not None and old.status in ("done", "dropped") and rec.get("op") == "add"
        if not recurred:
            return {**out, "old": old, "found": "requeue" if rec.get("queue") in EI.RETRYABLE else "recorded"}
        out.update(gen=gen + 1, rec={"prev": rec["id"]})          # the thread's item is done and needs fixing again = recurrence: new generation
    return out


def route_found(s: Ledger) -> str:
    return s["found"]


def told_unsure(s: Ledger) -> dict:
    # last create had an unknown outcome and returned no id: ⛔ no resubmitting new arguments under the same id (executor refuses), ⛔ no urging a retry
    return {"result": ("", "这个话题上次提交排期的结果不明(没读回单号),我不重复提交,在排期里看一眼有没有建上")}


def already_recorded(s: Ledger) -> dict:
    rec = s["rec"]
    if rec.get("status") == "unknown":                  # last submit not read back: ⛔ do not claim recorded, ⛔ do not resubmit with a new id
        return {"result": (rec["id"], f"这个话题上次提交到 {rec['id']} 的结果不明(没读回),我不重复提交")}
    return {"result": (rec["id"], f"这个话题之前已经{rec.get('said') or '记过排期'},不重复建")}


def _head(rec: dict) -> str:
    return f"这个话题之前已经{rec.get('said') or '记过排期'}"


def requeue_prepare(s: Ledger) -> dict:
    """Created last time but not handed to the dispatcher: go to the risk gate only if it still needs fixing and the old item's full text is readable."""
    c: Case = s["c"]
    iid, head = s["rec"]["id"], _head(s["rec"])
    if c.ans.action != "fix":
        return {"result": (iid, head + ",这次判不用修,没交派活器"), "mode": ""}
    old = s.get("old") or _read_one(c, iid)
    if old is None:
        return {"result": (iid, head + ",但这次读不到原排期全文、判不了风险,没交派活器,再说一次我补上"), "mode": ""}
    return {"mode": "requeue", "iid": iid, "risk_item": old}


def route_requeue(s: Ledger) -> str:
    return "gate" if s["mode"] == "requeue" else "stop"


def match_target(s: Ledger) -> dict:
    c: Case = s["c"]
    by_id = {it.id: it for it in c.cands}
    prev = s["rec"].get("prev")
    mine = next((it for it in c.cands if filing.tagged(it, f"{EI.TAG} {c.root}") and it.id != prev), None)
    target = mine or by_id.get(str(c.ans.extra.get("existing") or "").strip()) or by_id.get(prev or "")
    if target is not None and not (c.ans.action == "fix" and target.status in ("done", "dropped")):
        found = "note"
    else:
        found = "add" if c.ans.action == "fix" else "nothing"
    return {"target": target, "found": found, "mode": "item", "old": mine, "queued": "", "q": ""}


def route_match(s: Ledger) -> str:
    return s["found"]


def nothing_to_file(s: Ledger) -> dict:
    return {"result": ("", "")}


def add_note(s: Ledger) -> dict:
    c: Case = s["c"]
    target = s["target"]
    out, _ = EI._run(c.ex, "backlog.note", {"id": target.id, "text": s["notes"][:1800]}, c.kind, c.sender, _rid(s, "note", target.id))
    said = f"备注到已有排期 {target.id}({EI.STATUS_CN.get(target.status, '在排队')})"
    # this thread created an item (marked in notes) but the thread record was not saved (process stopped after create): hand to the dispatcher, ⛔ no second add (new arguments under the same id are refused)
    mine = s.get("old") is not None and target is s["old"]
    gate = out.status == "succeeded" and mine and c.ans.action == "fix" and target.status == "open"
    return {"out": out, "op": "note", "iid": target.id, "said": said, "tries": _settled(s["tries"], s["gen"], "note", target.id, out),
            "risk_item": target, "step": "gate" if gate else "record"}


def route_written(s: Ledger) -> str:
    return s["step"]


def _reused(c: Case, iid: str) -> tuple[str, str]:
    """Dedup reused an old item: already queued / not in queued state → (record status, plain words), ⛔ do not hand over again (it would move to the queue end); should hand over → ("", "")."""
    from gideon.coord import ops
    old = next((it for it in c.cands if it.id == iid), None)
    if old is None:
        old = _read_one(c, iid)
    try:
        listed = iid in ops.order_ids()
    except Exception:                        # the note is written: ⛔ do not lose the thread record over a failed queue read; treat as undecidable, do not dispatch
        listed, old = False, None
    if listed:
        return "succeeded", ",它本来就在派活队列里"
    if old is None or old.status != "open":
        return "succeeded", ",它现在不是排队状态,没另交派活器"
    return "", ""


def add_ticket(s: Ledger) -> dict:
    c: Case = s["c"]
    notes, target = s["notes"], s.get("target")
    if target is not None:          # the item for the same thing is done but still needs fixing = recurrence: create anew and point to it in notes
        notes += f"\nRelated done backlog item: {target.id} (fixed the same class of issue; recurred / incomplete fix)"
    risky = _risk({**s, "notes": notes})
    out, res = EI._run(c.ex, "backlog.add", {"title": s["title"], "kind": "bug", "priority": "P1",
                                             "expert": str(c.ctx.get("expert") or "gideon-dev"), "acceptance": s["acc"],
                                             "notes": notes[:3000], "auto": not risky},
                       c.kind, c.sender, _rid(s, "add"))
    iid = str(res.get("id") or "")
    update = {"out": out, "op": "add", "iid": iid, "notes": notes, "tries": _settled(s["tries"], s["gen"], "add", "", out),
              "risk_item": None, "said": "", "step": "record"}
    if out.status != "succeeded" or not iid:
        return update
    said, q, queued = f"建了排期 {iid}", "", ""
    if res.get("created") is False:       # dedup reuse: ⛔ do not call it new
        said = f"认出已有排期 {iid},内容补进它的备注、没另建"     # op stays add: needing a fix after this one is done = recurrence, recognised likewise
        q, queued = _reused(c, iid)
    return {**update, "said": said, "q": q, "queued": queued, "step": "record" if q else "gate"}


def risk_gate(s: Ledger) -> dict:
    return {"risk": _risk(s, s.get("risk_item"))}


def route_risk(s: Ledger) -> str:
    return "hold" if s["risk"] else "enqueue"


def hold_for_auth(s: Ledger) -> dict:
    """Involves authorisation / spending / public exposure: create but do not enqueue (queue.add would refuse anyway), tell him to authorise first."""
    why = f"(涉及「{s['risk']}」,要你先授权,没交派活器)"
    if s["mode"] == "requeue":          # do not record risky: stay failed, judged again next time by the then conclusion + old item text
        return {"result": (s["iid"], _head(s["rec"]) + why)}
    return {"q": "risky", "queued": why}


def route_held(s: Ledger) -> str:
    return "stop" if s["mode"] == "requeue" else "record"


def enqueue(s: Ledger) -> dict:
    c: Case = s["c"]
    tries = dict(s["tries"])

    def rid(op: str, target: str = "") -> str:
        return _rid(s, op, target)

    def settle(op: str, target: str, out) -> None:
        tries.update(_settled(tries, s["gen"], op, target, out))

    q, queued = EI._queue(c.ex, s["iid"], rid, settle, c.kind, c.sender)
    return {"q": q, "queued": queued, "tries": tries}


def route_queued(s: Ledger) -> str:
    return "requeue" if s["mode"] == "requeue" else "record"


def save_requeue(s: Ledger) -> dict:
    _save(s, queue=s["q"])
    return {"result": (s["iid"], _head(s["rec"]) + s["queued"])}


def save_record(s: Ledger) -> dict:
    out, iid, said = s["out"], s["iid"], s["said"]
    if out.status == "unknown":
        said = f"提交了排期但读回没对上(结果不明),我不重复提交{(',单号可能是 ' + iid) if iid else ''}"
    elif out.status != "succeeded" or not iid:
        _save(s)                                                  # record the failure count: retry with a new id next time
        why = ':' + sysbot.short(out.message, 80) if out.message else ''
        return {"result": ("", f"这次没记进排期({out.status}{why}),再说一次「写排期」我重试")}
    _save(s, id=iid, status=out.status, said=said, op=s["op"], queue=s["q"])
    return {"result": (iid, said + s["queued"])}


@lru_cache(maxsize=1)
def filing_app():
    nodes = {f.__name__: f for f in (find_record, told_unsure, already_recorded, requeue_prepare, match_target, add_note, add_ticket,
                                     nothing_to_file, risk_gate, hold_for_auth, enqueue, save_requeue, save_record)}
    return FG.build(
        Ledger, nodes, entry="find_record",
        edges=[(n, FG.END) for n in ("told_unsure", "already_recorded", "nothing_to_file", "save_requeue", "save_record")],
        branches={"find_record": (route_found, {"unsure": "told_unsure", "requeue": "requeue_prepare", "recorded": "already_recorded",
                                                "match": "match_target"}),
                  "requeue_prepare": (route_requeue, {"gate": "risk_gate", "stop": FG.END}),
                  "match_target": (route_match, {"note": "add_note", "add": "add_ticket", "nothing": "nothing_to_file"}),
                  "add_note": (route_written, {"gate": "risk_gate", "record": "save_record"}),
                  "add_ticket": (route_written, {"gate": "risk_gate", "record": "save_record"}),
                  "risk_gate": (route_risk, {"hold": "hold_for_auth", "enqueue": "enqueue"}),
                  "hold_for_auth": (route_held, {"stop": FG.END, "record": "save_record"}),
                  "enqueue": (route_queued, {"requeue": "save_requeue", "record": "save_record"})},
        name=FILING)


def file(case: Case) -> tuple[str, str]:
    return FG.invoke_detached(filing_app(), {"c": case})["result"]
