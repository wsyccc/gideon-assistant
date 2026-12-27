# -*- coding: utf-8 -*-
"""Routing graph `coord-turn` for one coordinator message (diagram in docs/design/coordinator.md): recognise intent → one node per branch;
"why / change the plan" goes analyse → propose (versioned, opens a `coord-plan` thread that waits for confirmation). No checkpointer: done when the message is done."""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, TypedDict

from feishu_bot import coordbot as CB
from feishu_bot import coordplanflow as CPF
from feishu_bot import sysbot
from gideon.adapters import flowgraph as FG
from gideon.coord import analyze as AN
from gideon.coord import ops

FLOW = "coord-turn"


@dataclass
class Ctx:
    shared: Path
    root: str
    mid: str
    actor_id: str
    text: str
    ex: Any
    kind: str
    sender: str
    bl_factory: Callable
    ctx_fn: Callable = lambda: ""
    dispatch_text: Callable = lambda: ""
    analyze: Callable | None = None
    action: str | None = None          # action chosen by the model; None = degraded (code recognition only)
    strict_writes: bool = False
    parent: str | None = None          # the message he explicitly replied to
    seen: Callable = lambda shown: False


class State(TypedDict, total=False):
    c: Any
    t: str
    f: dict              # facts recognised by classify; pick chooses one path in a fixed order
    st: dict             # this thread's coord.json record on entry
    plan: Any            # the newly analysed plan
    error: str
    reply: str


# ---------------------------------------------------------------- recognise intent

def _queue_words(c: Ctx, t: str, legacy: bool) -> dict:
    """Pause / resume / jump the queue: questions, negations and mere discussion are ⛔ not commands; jump-the-queue accepts only a direct affirmative sentence."""
    action = c.action
    asking = bool(CB.QUESTION_RE.search(t) or CB.NEG_RE.search(t) or CB.DISCUSS_RE.search(t))
    direct = CB.direct_words(t)
    if asking:
        return {"pause": False, "resume": False, "after": None, "front": None}
    loose = legacy and not c.strict_writes
    pause = CB.PAUSE_RE.search(t) if loose else (legacy or action == "pause") and CB.DIRECT_PAUSE_RE.fullmatch(direct)
    resume = CB.RESUME_RE.search(t) if loose else (legacy or action == "resume") and CB.DIRECT_RESUME_RE.fullmatch(direct)
    after = CB.AFTER_RE.fullmatch(direct) if legacy or action == "after" else None
    front = CB.FRONT_RE.fullmatch(direct) if legacy or action == "front" else None
    return {"pause": bool(pause), "resume": bool(resume), "after": after.groups() if after else None,
            "front": front.group(1) if front else None}


def classify(s: State) -> dict:
    c: Ctx = s["c"]
    if c.actor_id != CB.APPROVER:
        return {"f": {"owner": False}}
    t = (c.text or "").strip()
    n = sysbot.norm(t)
    st = CB._read(c.shared).get(c.root) or {}
    plan_d, action = st.get("plan"), c.action
    legacy = action is None
    word = sysbot.is_do(t) or sysbot.is_fix(t)
    cancel = plan_d and (CB.CANCEL_RE.match(n) if legacy else action == "cancel" and CB.CANCEL_RE.fullmatch(n))
    confirm = plan_d and (CB.CONFIRM_RE.match(n) or word if legacy else
                          action == "confirm" and (word or n in {"派吧", "就这样派吧", "写进排期", "写到排期"}))
    why = ""
    if legacy and CB.WHY_RE.search(t):
        why = "coord" if CB.COORD_TOPIC_RE.search(t) else "other"
    refs = (CB._refs(t, c.shared, c.root, parent=c.parent, strict=c.strict_writes, seen=c.seen)
            if legacy or action == "add" else [])
    revise = action == "analyze" or bool(legacy and plan_d and not (
        CB.QUESTION_RE.search(t) and not CB.COORD_TOPIC_RE.search(t) and not _about_plan(t)))
    f = {"owner": True, "cancel": bool(cancel), "confirm": bool(confirm), "why": why, "refs": refs, "revise": revise,
         "already": bool(not plan_d and st.get("confirmed") and (action == "confirm" or word)),
         "list": bool(CB.LIST_RE.search(t) if legacy else action == "list"),
         "status": bool(CB.STATUS_RE.search(t) if legacy else action == "status"),
         **_queue_words(c, t, legacy)}
    return {"t": t, "st": st, "f": f}


def _about_plan(t: str) -> bool:
    return any(w in t for w in ("方案", "这几", "那几"))


def pick(s: State) -> str:
    """Pick one path in a fixed order; none applies = pass (hand back to the existing flow)."""
    f = s["f"]
    if not f["owner"]:
        return "pass"
    if f["cancel"]:
        return "cancel"
    if f["already"]:
        return "already"
    if f["confirm"]:
        return "confirm"
    if f["why"]:
        return "analyze" if f["why"] == "coord" else "pass"
    for label in ("pause", "resume", "after", "front"):
        if f[label]:
            return label
    if isinstance(f["refs"], str):
        return "tip"
    if f["refs"]:
        return "add"
    if f["list"]:
        return "list"
    if f["status"]:
        return "status"
    return "analyze" if f["revise"] else "pass"


# ---------------------------------------------------------------- plan: discard / already dispatched / confirm

def cancel(s: State) -> dict:
    c = s["c"]
    CB.set_plan(c.shared, c.root, None, "cancel")
    return {"reply": "好,这个方案作废了,没建任何单。"}


def already(s: State) -> dict:
    # ⛔ never return None: it would fall into the old "fix" flow and file another automatic item
    return {"reply": "这个话题的方案已经建单入队了,不会重复建;要看进展说「派活状态」。"}


def confirm(s: State) -> dict:
    c, st = s["c"], s["st"]
    return {"reply": CB.confirm(c.shared, c.root, c.mid, CB._plan_load(st["plan"]), ex=c.ex, kind=c.kind,
                                sender=c.sender, question=st.get("question") or "", bl_factory=c.bl_factory)}


# ---------------------------------------------------------------- queue and backlog

def pause(s: State) -> dict:
    c = s["c"]
    out, _ = CB._run(c.ex, "queue.pause", {}, c.kind, c.sender, CB._rid(c.mid, "pause"))
    return {"reply": "已暂停自动派(读回确认:暂停中)。正在做的那条做完为止,新的不会再起。要继续直接告诉我。"
            if out.status == "succeeded" else f"暂停没成功({out.status}):{out.message}"}


def resume(s: State) -> dict:
    c = s["c"]
    out, _ = CB._run(c.ex, "queue.resume", {}, c.kind, c.sender, CB._rid(c.mid, "resume"))
    return {"reply": "已恢复自动派(读回确认:没有暂停)。" if out.status == "succeeded"
            else f"恢复没成功({out.status}):{out.message}"}


def _insert(c: Ctx, params: dict, tag: str) -> dict:
    out, res = CB._run(c.ex, "queue.insert_after", params, c.kind, c.sender, CB._rid(c.mid, tag))
    return {"reply": CB._enqueue_reply(res, out)}


def after(s: State) -> dict:
    one, other = s["f"]["after"]
    return _insert(s["c"], {"ids": one, "after": other}, "after")


def front(s: State) -> dict:
    return _insert(s["c"], {"ids": s["f"]["front"], "after": ops.FRONT}, "front")


def tip(s: State) -> dict:
    return {"reply": s["f"]["refs"]}


def add(s: State) -> dict:
    c = s["c"]
    out, res = CB._run(c.ex, "queue.add", {"ids": " ".join(s["f"]["refs"])}, c.kind, c.sender, CB._rid(c.mid, "add"))
    return {"reply": CB._enqueue_reply(res, out)}


def list_backlog(s: State) -> dict:
    c = s["c"]
    out, res = CB._run(c.ex, "backlog.list", {}, c.kind, c.sender)
    if out.status != "succeeded":
        return {"reply": f"读不到排期库({out.status}):{out.message}"}
    if c.strict_writes:
        lines = [line for line in str(res.get("text") or "").splitlines() if re.match(r"^\d+\. bl-", line)][:5]
        CB._remember(c.shared, c.root, listed=(res.get("ids") or [])[:len(lines)], listed_mid=c.mid, listed_reply_mids=[])
        body = "\n".join(lines) or "没有在办的排期。"
        return {"reply": (f"结论:在办排期共 {res.get('total')} 条，这里列前 {len(lines)} 条。\n发生了什么:\n{body}\n"
                          "要你做什么:想派哪几条,告诉我派第几个、或派哪个排期号。")}
    CB._remember(c.shared, c.root, listed=res.get("ids") or [])
    return {"reply": f"在办排期(共 {res.get('total')} 条,按优先级分组;想派哪几条,告诉我派第几个):\n{res.get('text')}"}


def status(s: State) -> dict:
    c = s["c"]
    out, res = CB._run(c.ex, "dispatch.status", {}, c.kind, c.sender)
    qo, q = CB._run(c.ex, "queue.status", {}, c.kind, c.sender)
    if out.status != "succeeded":
        return {"reply": f"读不到派活状态({out.status}):{out.message}"}
    cur = f"正在做 {res['current']}「{res['current_title']}」" if res.get("current") else "现在没有在做的"
    order = q.get("order") or [] if qo.status == "succeeded" else []
    qs = "、".join(r["id"] for r in order[:8]) or "空"
    return {"reply": (f"派活器{'在跑' if res.get('running') else '没在跑'}{',已暂停自动派' if res.get('paused') else ''};{cur}。\n"
                      f"队列({res.get('queue_len')} 条):{qs}。"
                      + (f"\n卡住的:{'、'.join(res['blocked'])}" if res.get("blocked") else ""))}


# ---------------------------------------------------------------- analyse → propose (versioned)

def _prior(s: State) -> AN.Plan | None:
    """A pending plan plus something new = a revision; a "why" naming a backlog item is a new question and does not carry the previous version."""
    plan_d = s["st"].get("plan")
    return CB._plan_load(plan_d) if plan_d and not s["f"]["why"] else None


def analyze(s: State) -> dict:
    """Propose (⛔ no items filed or queued). Errors in the analysis itself are recorded in state and take the honest branch."""
    c, prior = s["c"], _prior(s)
    bl, ctx_text, dispatch_text = c.bl_factory(), c.ctx_fn(), c.dispatch_text()
    try:
        plan = (c.analyze or AN.analyze)(s["t"], ctx_text, bl, dispatch_text, prior=prior,
                                         revision=s["t"] if prior else "")
    except Exception as e:  # broad on purpose: the analysis itself failed, say so, file nothing
        return {"error": type(e).__name__, "plan": None}
    return {"error": "", "plan": plan}


def analyzed(s: State) -> str:
    if s["error"]:
        return "error"
    return "none" if s["plan"] is None else "ok"


def analysis_error(s: State) -> dict:
    c = s["c"]
    CB.set_plan(c.shared, c.root, None)      # analysis failed: discard the old plan, ⛔ so "dispatch it like that" cannot run a version with what he wanted removed
    return {"reply": f"这次没分析成({s['error']}),没建任何单。你可以再问一次。"}


def analysis_none(s: State) -> dict:
    c = s["c"]
    CB.set_plan(c.shared, c.root, None)
    return {"reply": "强模型这次都没给出可用的分析(Codex、Claude 都没成),我不编结论,也没建任何单。稍后再问我一次。"}


def propose(s: State) -> dict:
    """Record this version (version + 1, the old version's thread finished) and open its confirmation thread."""
    c, plan = s["c"], s["plan"]
    orig = (CB._read(c.shared).get(c.root) or {}).get("question") if _prior(s) else None
    version = CB.set_plan(c.shared, c.root, CB._plan_dump(plan) if plan.proposals else None,
                          question=orig or s["t"], plan_mid=c.mid)
    if plan.proposals:
        CPF.open_plan(c.shared, c.root, version, plan)
    return {"reply": AN.render(plan)}


_ENDS = ("cancel", "already", "confirm", "pause", "resume", "after", "front", "tip", "add", "list", "status",
         "analysis_error", "analysis_none", "propose")


@lru_cache(maxsize=1)
def build() -> Any:
    nodes = {"classify": classify, "cancel": cancel, "already": already, "confirm": confirm, "pause": pause,
             "resume": resume, "after": after, "front": front, "tip": tip, "add": add, "list": list_backlog,
             "status": status, "analyze": analyze, "analysis_error": analysis_error, "analysis_none": analysis_none,
             "propose": propose}
    picks = {k: k for k in ("cancel", "already", "confirm", "pause", "resume", "after", "front", "tip", "add", "list",
                            "status", "analyze")}
    return FG.build(State, nodes, entry="classify", edges=[(n, FG.END) for n in _ENDS],
                    branches={"classify": (pick, {**picks, "pass": FG.END}),
                              "analyze": (analyzed, {"error": "analysis_error", "none": "analysis_none", "ok": "propose"})},
                    name=FLOW)


def run(ctx: Ctx) -> str | None:
    """→ reply text; not coordination talk / wrong identity → None (hand back to the existing flow)."""
    return build().invoke({"c": ctx}).get("reply")
