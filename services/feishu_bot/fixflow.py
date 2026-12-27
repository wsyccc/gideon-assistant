# -*- coding: utf-8 -*-
"""The system bot's repair graph `sys-fix` (`sysbot.run_fix`; docs/design/sysbot-fix-flow.md).

read context → dedup → ack → repair program → [fixed / need_alex answer directly / else → file a backlog item] → receipt.
Wording (Chinese by design) and filing criteria live in `sysbot`; this only decides which step runs. **No checkpointer** (`FG.invoke_detached`, not inherited when nested in another graph): the repair program can write to devices, never rerun from the middle;
dedup relies on `fixes.json` (by thread root) and the button card's `fix_started`.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, TypedDict

from feishu_bot import sysbot
from feishu_bot.evcheck import keep_proof
from gideon.adapters import flowgraph as FG
from gideon.coord import filing

FIX = "sys-fix"
FINDING_BUDGET = 1500          # max chars of investigation findings handed to the repair program
NOTE_BUDGET = 800              # max chars of the backlog note (`sysbot.schedule` takes this many chars of extra)


@dataclass
class Repair:
    shared: Path
    root: str
    mid: str
    text: str
    bl_factory: Callable
    fixer: Callable | None = None
    thread_fn: Callable | None = None
    ack: Callable | None = None
    finding: str = ""                  # root cause / what to fix, as found by the investigation
    diag: tuple = ("", "")             # the investigation's (conclusion, what happened), merged into the single final reply
    cancelled: Callable | None = None


class State(TypedDict, total=False):
    r: Any
    ctx: Any
    fx: Any             # repair program result (fixsession.Fix)
    why: str            # class name of the repair program's crash
    item: Any
    note_queued: str    # what to say honestly when the filed item does not read back
    step: str
    reply: str          # empty = this batch is void (caller must not reply)


def read_context(s: State) -> dict:
    r: Repair = s["r"]
    ctx = sysbot.load_ctx(r.shared, r.root) or sysbot.fallback_ctx(r.shared, r.root, r.thread_fn, said=r.text, finding=r.finding)
    if not ctx:
        return {"ctx": None, "reply": sysbot.reply3("这个话题里我没读到任何内容", "没法按它建排期", "把要修的事直接说一句")}
    return {"ctx": ctx}


def route_context(s: State) -> str:
    return "found" if s["ctx"] else "missing"


def dedupe(s: State) -> dict:
    """Repair / file only once per thread."""
    r: Repair = s["r"]
    with sysbot.txn(r.shared) as d:
        if r.root in d:
            return {"step": "done", "reply": sysbot._already(d[r.root])}
    return {"step": "session" if r.fixer is not None else "file", "fx": None, "why": ""}


def route_dedupe(s: State) -> str:
    return s["step"]


def send_ack(s: State) -> dict:
    """The repair program runs for long: acknowledge first; if a new message arrived in the thread after replying → do not start it, file nothing."""
    r: Repair = s["r"]
    if r.ack:
        r.ack(sysbot.ACK)
    if r.cancelled and r.cancelled():
        return {"step": "superseded", "reply": ""}
    return {"step": "go"}


def route_ack(s: State) -> str:
    return s["step"]


def fix_session(s: State) -> dict:
    r: Repair = s["r"]
    found = f"\n(先查到的:{keep_proof(r.finding, FINDING_BUDGET)})" if r.finding else ""
    try:
        return {"fx": r.fixer(sysbot.ctx_block(s["ctx"]), r.thread_fn() if r.thread_fn else "", r.text + found)}
    except Exception as e:  # noqa: BLE001 -- session crashed: fall back to filing, this "fix" is not lost
        return {"fx": None, "why": f"({type(e).__name__})"}


def route_session(s: State) -> str:
    fx = s["fx"]
    return "direct" if fx is not None and fx.status in ("fixed", "need_alex") else "file"


def direct_reply(s: State) -> dict:
    from feishu_bot import fixsession
    from feishu_bot.modelturn import mask_secrets      # raw device text returned by the repair program: mask credentials before storing / sending
    r, fx = s["r"], s["fx"]
    if fx.status == "fixed":
        with sysbot.txn(r.shared) as d:
            d.setdefault(r.root, {"status": "fixed", "src_mid": r.mid, "title": s["ctx"].get("title", ""),
                                  "evidence": mask_secrets(fx.evidence)[:300]})
    return {"reply": mask_secrets(fixsession.render(fx))}


def _extra(s: State) -> str:
    """Investigation and repair-program conclusions for the backlog note; verified quotes are kept when the conclusion is too long."""
    from feishu_bot.modelturn import mask_secrets
    r, fx = s["r"], s["fx"]
    extra = f"修复会话结论:{fx.conclusion}。要改的代码:{fx.code_change or fx.what_happened}" if fx else ""
    if r.finding:
        head = "话题调查结论:"
        extra = head + keep_proof(r.finding, NOTE_BUDGET - len(head)) + (f"\n{extra}" if extra else "")
    return mask_secrets(extra)


def file_ticket(s: State) -> dict:
    """Dedup check and filing under one thread lock (a concurrent one cannot slip in). If filing fails say so and record no fix; he can reply again to retry."""
    r: Repair = s["r"]
    # once the repair program ran there may be side effects: never drop the result and let a new batch rerun (only void when no repair program is configured)
    if r.fixer is None and r.cancelled and r.cancelled():
        return {"step": "replied", "reply": ""}
    with sysbot.txn(r.shared) as d:
        if r.root in d:
            return {"step": "replied", "reply": sysbot._already(d[r.root])}
        try:
            extra = _extra(s)
            bl = r.bl_factory()
            it = sysbot.schedule(r.root, s["ctx"], r.text, bl, extra=extra)
            note = sysbot.queued_note(bl, it.id, filing.reuse_uid(it)) or sysbot.unlanded_note(bl, it, f"通知话题 {r.root}")
        except Exception as e:  # noqa: BLE001
            return {"step": "replied",
                    "reply": sysbot.reply3("这条还没排上", f"建排期失败({type(e).__name__})", "过一会儿再点一次确认")}
        d[r.root] = {"backlog_id": it.id, "src_mid": r.mid, "status": "scheduled", "title": s["ctx"].get("title", "")}
    return {"step": "filed", "item": it, "note_queued": note}


def route_filed(s: State) -> str:
    return s["step"]


def receipt(s: State) -> dict:
    """The single final reply: backlog id and who takes over come only from code."""
    from feishu_bot.modelturn import mask_secrets
    r, fx, it = s["r"], s["fx"], s["item"]
    concl, what = r.diag
    note = ""
    if fx is not None:
        concl, note = concl or fx.conclusion, ("我自己起的修复程序查过了,这一步要改代码" if fx.status == "need_code"
                                               else "我自己起的修复程序这次没修成,转成排期接着查")
    elif r.fixer is not None:
        note = f"我自己起的修复程序这次没跑通{s['why']},转成排期改代码"
    dup = filing.reused_text(it)
    todo = s["note_queued"] or (f"{dup}修好后我在这个话题里回结果和证据。" if dup else
                                f"已排期 {it.id},派活器会自动接手改代码,修好后我在这个话题里回结果和证据。")
    return {"reply": mask_secrets(sysbot.reply3(concl, what, f"不用你管。{todo}", note))}


@lru_cache(maxsize=1)
def app():
    nodes = {f.__name__: f for f in (read_context, dedupe, send_ack, fix_session, direct_reply, file_ticket, receipt)}
    return FG.build(
        State, nodes, entry="read_context",
        edges=[("direct_reply", FG.END), ("receipt", FG.END)],
        branches={"read_context": (route_context, {"found": "dedupe", "missing": FG.END}),
                  "dedupe": (route_dedupe, {"done": FG.END, "session": "send_ack", "file": "file_ticket"}),
                  "send_ack": (route_ack, {"superseded": FG.END, "go": "fix_session"}),
                  "fix_session": (route_session, {"direct": "direct_reply", "file": "file_ticket"}),
                  "file_ticket": (route_filed, {"replied": FG.END, "filed": "receipt"})},
        name=FIX)


def run(r: Repair) -> str:
    return FG.invoke_detached(app(), {"r": r})["reply"]      # also called from the button card's decision graph (with checkpoints)
