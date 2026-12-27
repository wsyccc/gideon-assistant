# -*- coding: utf-8 -*-
"""Things Alex must decide -> Gideon system bot card with 做 / 不做 (do / skip) buttons. Design doc: docs/design/owner-decide.md;
the flow is a LangGraph graph: this module only supplies the check node and hooks; the decision part uses the generic decision node `decidegraph.py`
(design doc docs/design/decide-graph.md, graph drawn there).

Once an external chat used for "reply 'do' in the thread to approve" goes away there is nowhere to reply; upgrades belong to Gideon anyway,
so what gets decided is always a **Gideon backlog item**: the caller first creates it with `gideon-dev backlog add` (not auto), then calls this capability to send the card;
做 (do) = queue the item for auto dispatch via the executor's `queue.add` (only_open) (order.txt read back); 不做 (skip) = record a note via `backlog.note`, no dispatch.
⛔ No "run a caller-supplied command on press": card buttons live on the public internet; running arbitrary commands from a callback hands out a shell.

- Capability `notify.owner_decide` (write, server): graph `owner-decide` (thread = `owner-decide:<ask id>`, NAS PG checkpoints):
  check (params / item in the backlog and open|blocked / not risky / dev-session dry-run, compute item version) -> generic decision nodes record -> send -> stop at wait.
  Rejected / unsent threads are deleted (the same request_id can restart once fixed). verify: thread snapshot's message_id matches + message read back by id exists.
  Dev sessions (`GIDEON_DISPATCH_SESSION`) default to dry-run; `real=true` allowed once per session (as notify.owner_push).
- Button value = {"ownerdecide": ask id, "thread", "wait", "ver", "choice"}; `services/feishu_bot/bot.py::handle_card_action` forwards to `handle_action`:
  only Alex; the toast is decided synchronously; the job claims via `run_thread(resume, interrupt_id)` (thread lock + consume interrupt: double clicks / redelivery count once).
  On 做, re-read the item before executing: version changed (title / scope / expert edited) -> don't execute, card says void; not open -> don't queue.
  Failure (before side effects) -> back to pending, next round of buttons, next click uses a new request_id; unknown outcome recorded as unknown, never released again; if the handling process died, another click resumes from the checkpoint,
  and re-entry after mark(pushing) only reads back the receipt of the same request_id.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from . import decidegraph as DG

log = logging.getLogger(__name__)

CAP_ID = "notify.owner_decide"
CATEGORY = "shared.upgrade"
FLOW = "owner-decide"            # graph name / thread prefix / request_id prefix (owner-decide:<ask id>:<choice>:<attempt>)
ON_DO = ("queue", "note")
OPEN_STATES = {"queue": ("open",), "note": ("open", "blocked")}   # the dispatcher only picks open: a blocked item would be queued but never picked
BODY_MAX = 6000                  # body limit: over it, refuse to send (never truncate: Alex would decide on a card missing later conditions / commands)
MD_CHUNK = 1500                  # characters per markdown block of a legacy card (longer is split, never truncated)
LINE_MAX = MD_CHUNK - 10         # single line limit: longer doesn't fit one markdown block (never hard-cut a command line)
VERSION_FIELDS = ("title", "kind", "expert", "acceptance", "notes")   # "which version is being decided": changes to these void the old card
#: button table: the only source of labels and criteria -- button text, hints, result card and toasts all come from here; button values accept only these keys
CHOICES = (DG.Choice("do", "做", "primary"), DG.Choice("skip", "不做"))


def ask_id_for(request_id: str) -> str:
    return "od-" + hashlib.sha256(request_id.encode()).hexdigest()[:10]


def _now_iso(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds")


def version_of(it: Any) -> str:
    """The item's "decision version": hash of title / kind / expert / acceptance / notes (not status, auto, log: queuing itself changes those)."""
    doc = [getattr(it, f, "") for f in VERSION_FIELDS]
    return hashlib.sha256(json.dumps(doc, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:12]


def _word(choice: str) -> str:
    return DG.label_of(_SPEC, choice)


# ---------------------------------------------------------------- cards

def _chunks(text: str) -> list[str]:
    """Group lines into blocks of <= MD_CHUNK; a code fence spanning blocks is closed and reopened in each with **its original fence** (``` / ~~~, with language tag); never truncate.
    Over-long single lines are already refused in owner_decide (LINE_MAX)."""
    out, cur, fence = [], [], ""
    for ln in (text or "").split("\n"):
        if cur and len("\n".join(cur + [ln])) > MD_CHUNK:
            out.append("\n".join(cur + ([fence[:3]] if fence else [])))
            cur = [fence] if fence else []
        cur.append(ln)
        st = ln.lstrip()
        if st.startswith(("```", "~~~")):
            fence = "" if fence and st.startswith(fence[:3]) else (fence or st)
    if cur:
        out.append("\n".join(cur))
    return [c for c in out if c.strip()] or [" "]


def _what(rec: dict) -> str:
    bid = rec.get("backlog", "")
    do = f"把排期 {bid} 入队,自动派 gideon-dev 去做" if rec.get("on_do", "queue") == "queue" else f"在排期 {bid} 记下你同意"
    return f"按「{_word('do')}」= {do};按「{_word('skip')}」= 只在排期 {bid} 记一笔,不派。来源:{rec.get('source') or '?'}。"


def decide_card(rec: dict, buttons: list[dict], extra: str = "") -> dict:
    """Cards with buttons must use the legacy structure (schema 2.0 rejects action); body goes into markdown blocks verbatim. Buttons come from decidegraph.buttons."""
    els = [{"tag": "markdown", "content": c} for c in _chunks(rec.get("body") or "")]
    if extra:
        els.append({"tag": "markdown", "content": extra[:MD_CHUNK]})
    els.append({"tag": "action", "actions": buttons})
    els.append({"tag": "note", "elements": [{"tag": "plain_text", "content": _what(rec)[:300]}]})
    return {"config": {"wide_screen_mode": True, "update_multi": True},
            "header": {"title": {"tag": "plain_text", "content": (rec.get("title") or "要你拍板")[:60]}, "template": "orange"},
            "elements": els}


def result_card(rec: dict) -> dict:
    bid, choice, status, detail = rec.get("backlog", ""), rec.get("choice", ""), rec.get("status", ""), rec.get("detail") or ""
    if status == "succeeded":
        head = (f"✅ 已入队:{bid} 会自动派去做" if rec.get("on_do", "queue") == "queue" else f"✅ 已记下你同意({bid})") \
            if choice == "do" else f"已记下「{_word('skip')}」({bid}),不派"
        color = "green" if choice == "do" else "grey"
    elif status == "skipped":
        head, color = f"⚠️ {bid} 没入队:{detail}", "yellow"
    elif status == "stale":
        head, color = f"⚠️ 这张卡作废,没执行:{detail}", "yellow"
    else:
        head, color = f"⚠️ 结果不明({status}):{bid} 有没有{'入队' if choice == 'do' else '记上'}没确认,⛔ 别再点", "yellow"
    els = [{"tag": "markdown", "content": c} for c in _chunks(rec.get("body") or "")]
    shown = detail and status not in ("skipped", "stale")
    els.append({"tag": "markdown", "content": f"**{head}**" + (f"\n{detail[:500]}" if shown else "")})
    return {"config": {"wide_screen_mode": True, "update_multi": True},
            "header": {"title": {"tag": "plain_text", "content": (rec.get("title") or "拍板")[:60]}, "template": color},
            "elements": els}


# ---------------------------------------------------------------- graph (check node + hooks of the generic decision node)

class State(DG.DecideState, total=False):
    backlog: str
    title: str
    body: str
    source: str
    on_do: str
    real: bool
    created: str
    send_rid: str       # request_id of the executor request that sent the card (the ask id derives from it)


def alex_target():
    """→ (Feishu client, Alex's recipient target). System bot, routed like the shared.upgrade category; reads config only, sends nothing."""
    from . import notifycat, notifyfeishu as NF
    from .config import registry
    table = notifycat.load()
    cat = table.categories[CATEGORY]
    bot = table.bots[cat.bot]
    return NF.default_fs_for(bot), NF.targets_for(cat, bot, registry(), only=("alex",))[0]


def _session_guard(ctx, preview: str, real: bool) -> str:
    """Dev-session dry-run → reason for refusing; allowed → ""."""
    from .core.executor import DISPATCH_SESSION_ENV
    sid = os.environ.get(DISPATCH_SESSION_ENV)
    if not sid:
        return ""
    if not real:
        return (f"dry-run (dev sessions don't send decision cards by default): would send -- {preview}; "
                "to really verify the card path add real=true (allowed once per dispatch session)")
    store = getattr(ctx, "store", None)
    if store is not None:
        since = datetime.fromtimestamp(time.time() - 30 * 86400, timezone.utc).isoformat(timespec="seconds")
        if store.count_attempts(CAP_ID, sid, since_iso=since) >= 1:
            return "this dev session already sent one real decision card (limit 1 per session) -- ⛔ not allowed again, use dry-run"
        store.mark_attempt(CAP_ID, sid)
    return ""


def plan(rec: dict, ask: str, choice: str) -> tuple[str, dict]:
    bid, src = rec["backlog"], rec.get("source") or "?"
    if choice == "do" and rec.get("on_do", "queue") == "queue":
        return "queue.add", {"ids": bid, "only_open": True}      # re-check open inside the lock
    return "backlog.note", {"id": bid, "text": f"Alex pressed 「{_word(choice)}」 on the Gideon decision card (ask {ask}, source {src})"}


@dataclass
class OwnerHooks:
    """This flow's hooks (one instance per call): card sending uses target, button clicks use backlog / run / patcher."""
    ctx: Any = None
    target: Any = None                    # (Feishu client, recipient); None = fetch alex_target()
    backlog: Any = None
    run: Callable | None = None           # run(capability id, params, request_id) → executor Outcome
    patcher: Callable | None = None       # patcher(message_id, card)
    send_called: bool = False
    flow: str = FLOW
    button_key: str = "ownerdecide"
    choices: tuple = CHOICES

    def bl(self):
        if self.backlog is None:
            from .dev.backlog import Backlog
            self.backlog = Backlog()
        return self.backlog

    # ---- check node (this flow's own validation) ----
    def check(self, s: State) -> dict:
        why, ver = self._refuse(s)
        return {"state": "refused", "detail": why} if why else {"version": ver, "detail": ""}

    def _refuse(self, s: State) -> tuple[str, str]:
        from .coord import ops
        bid, on_do, title, body = s.get("backlog", ""), s.get("on_do", ""), s.get("title", ""), s.get("body", "")
        if not ops.GB_RE.fullmatch(bid):
            return f"backlog must be a backlog id (bl-xxxxxxxx), not {bid!r}", ""
        if on_do not in ON_DO:
            return f"on_do must be one of {ON_DO}", ""
        if not title or not body.strip():
            return "title and body are both required (they are what the card shows)", ""
        if len(body) > BODY_MAX:
            return f"body is {len(body)} characters, over {BODY_MAX}: decision cards are ⛔ never truncated; put details in the item notes and only the points to decide on the card", ""
        if any(len(ln) > LINE_MAX for ln in body.split("\n")):
            return f"a body line is over {LINE_MAX} characters and does not fit one card block; split it or move long commands into a script", ""
        try:
            it = self.bl().read_back(bid)
        except Exception as e:  # backlog DB unreachable: nothing sent yet, a failure before any side effect
            return f"cannot read the backlog DB: {type(e).__name__}", ""
        if it is None:
            return f"item {bid} is not in the backlog (create it with gideon-dev backlog add first, then send the decision card)", ""
        if it.status not in OPEN_STATES[on_do]:
            return (f"item {bid} is now {it.status}; on_do={on_do} only accepts {'/'.join(OPEN_STATES[on_do])} "
                    "(the dispatcher only picks open items; done / dropped need no decision)"), ""
        if on_do == "queue" and (w := ops.risky(it)):
            return f"item {bid} involves 「{w}」, queue.add won't auto-queue it; such items need Alex's authorization in person, don't send a 「{_word('do')}」 button", ""
        why = _session_guard(self.ctx, f"title={title!r} item={bid} on_do={on_do}", bool(s.get("real")))
        return why, version_of(it)

    # ---- hooks of the generic decision node ----
    def card(self, s: dict, buttons: list[dict], note: str) -> dict:
        return decide_card(s, buttons, note)

    def result_card(self, s: dict) -> dict:
        return result_card(s)

    def send(self, s: dict, card: dict) -> str:
        from .connectors.feishu import FeishuError
        try:
            fs, tg = self.target or alex_target()
        except Exception as e:  # no secret / recipient: nothing sent yet
            raise DG.SendRejected(f"system bot cannot send: {type(e).__name__}: {str(e)[:120]}") from None
        self.send_called = True
        try:
            r = fs.send_card(tg.receive_id, card, key=f"owner-decide:{s['ask']}", id_type=tg.id_type)
        except FeishuError as e:
            if getattr(e, "api", False):          # explicit API rejection = not sent
                raise DG.SendRejected(f"Feishu rejected the decision card: {e}") from None
            raise
        return (r or {}).get("message_id") or ""

    def patch(self, message_id: str, card: dict) -> None:
        """Update the card; no patch function / it returns False (the bot's patch swallows exceptions and returns False) = not updated, raise so the node stays in the round."""
        if not self.patcher:
            raise RuntimeError("no card patch function")
        if self.patcher(message_id, card) is False:
            raise RuntimeError("card patch failed")

    def recheck(self, s: dict) -> tuple[str, str]:
        """Only 做 re-reads (what was approved must be the version at send time; queuing also needs open); 不做 just records. Read error raises → unreadable."""
        if s.get("choice") != "do":
            return "ok", ""
        it = self.bl().read_back(s["backlog"])
        if it is None:
            return "closed", "排期现在是 不在库里,没入队"
        if version_of(it) != s.get("version"):
            return "changed", f"排期 {s['backlog']} 在发卡后改过(标题 / 范围 / 专家 / 备注);要拍板请重发一张"
        if s.get("on_do", "queue") == "queue" and it.status != "open":
            return "closed", f"排期现在是 {it.status},没入队"
        return "ok", ""

    def execute(self, s: dict) -> tuple[str, str]:
        """Reached only after claim → pushing; re-entry (process died) uses the same request_id, the executor replays the receipt (no rerun)."""
        cap, params = plan(s, s["ask"], s["choice"])
        out = self.run(cap, params, s["request_id"])
        status, msg = out.status, out.message or ""
        res = (getattr(getattr(out, "receipt", None), "result", None) or {}) if out else {}
        if status == "succeeded" and cap == "queue.add" and s["backlog"] not in (res.get("queued") or []):
            return "skipped", str((res.get("skipped") or {}).get(s["backlog"]) or "队列读回里没有它")
        return ("unknown" if status == "running" else status), msg


_SPEC = OwnerHooks()


def check_route(s: State) -> str:
    return "refused" if s.get("state") == "refused" else "ok"


def build(hooks: OwnerHooks, cp: Any):
    from .adapters import flowgraph as FG
    d = DG.Decide(hooks)
    return FG.build(State, {"check": hooks.check, **d.nodes()}, entry="check", edges=d.edges(FG.END),
                    branches={"check": (check_route, {"ok": "record", "refused": FG.END}), **d.branches(FG.END)},
                    checkpointer=cp, name=FLOW)


def _checkpoints(ctx) -> DG.Checkpoints:
    return getattr(ctx, "owner_decide_checkpoints", None) or DG.default_checkpoints


# ---------------------------------------------------------------- capability

def owner_decide(params: dict, ctx) -> dict:
    from .connectors._remote import RemoteOutcomeUnknown
    from .core.executor import BeforeEffectError
    bid = str(params.get("backlog") or "").strip()
    body = str(params.get("body") or "")
    rid = getattr(ctx, "request_id", None) or f"owner-decide:{bid}:{hashlib.sha256(body.encode()).hexdigest()[:12]}"
    ask = ask_id_for(rid)
    init = {"ask": ask, "backlog": bid, "title": str(params.get("title") or "").strip()[:120], "body": body,
            "source": str(params.get("source") or "")[:40], "on_do": str(params.get("on_do") or "queue"),
            "real": bool(params.get("real")), "created": _now_iso(time.time()), "send_rid": rid}
    hooks = OwnerHooks(ctx=ctx, target=getattr(ctx, "owner_decide_target", None), backlog=getattr(ctx, "backlog", None))
    from .adapters import flowgraph as FG
    try:
        with _checkpoints(ctx)(FLOW) as cp:
            existed = False                  # a thread for this request_id existed before this call = the card may already be out
            try:
                existed = DG.peek(build(hooks, cp), FLOW, ask)[0].created_at is not None
                r = FG.run_thread(build(hooks, cp), FLOW, ask, init)
            except FG.FlowError as e:
                if "is running elsewhere" in str(e):     # another request with this request_id is sending / a click is being handled: card sent = existing, else unknown
                    _snap, cur = DG.peek(build(hooks, cp), FLOW, ask)
                    if cur.get("message_id"):
                        return {"ask_id": ask, "message_id": cur["message_id"], "backlog": bid,
                                "on_do": cur.get("on_do", init["on_do"]), "existing": True}
                    raise RemoteOutcomeUnknown("the same request is sending the decision card elsewhere; that one's result counts") from None
                if hooks.send_called:
                    raise RemoteOutcomeUnknown(f"graph error after sending the decision card, outcome unknown: {str(e)[:120]}") from None
                if existed:                  # old thread cannot run (flow changed / lock lost / checkpoint gone): an earlier card may be out, don't report "not sent"
                    raise RemoteOutcomeUnknown(f"the ask already has a thread (an earlier card may be out), graph did not run: {str(e)[:120]}") from None
                raise BeforeEffectError(f"decision graph did not start (no card sent): {str(e)[:160]}") from None
            except Exception as e:  # broad catch is intentional -- error before sending = not sent; after = unknown
                if hooks.send_called or existed:
                    raise RemoteOutcomeUnknown(f"graph error after sending / with an existing thread, outcome unknown: {type(e).__name__}") from None
                raise BeforeEffectError(f"decision graph did not start (no card sent): {type(e).__name__}: {str(e)[:160]}") from None
            v = r.values
            if v.get("state") in ("refused", "rejected"):
                try:
                    DG.drop_thread(cp, FLOW, ask, r.checkpoint_id)     # re-check inside the lock that it is still this refusal before deleting
                except Exception as e:  # broad catch is intentional -- failing to delete doesn't change "not sent" (the same request gets the old refusal; use a new request_id)
                    log.warning("ask %s: failed to delete the thread after refusal: %s", ask, type(e).__name__)
                raise BeforeEffectError(v.get("detail") or "refused to send")
    except FG.FlowError as e:                     # checkpoint unreachable (pg_checkpointer refuses at entry): nothing sent
        raise BeforeEffectError(f"decision graph checkpoint unavailable (no card sent): {e}") from None
    if v.get("sent") == "unknown" and not v.get("message_id"):
        raise RemoteOutcomeUnknown(f"decision card send outcome unknown: {v.get('detail') or ''}")
    out = {"ask_id": ask, "message_id": v.get("message_id", ""), "backlog": bid, "on_do": v.get("on_do", init["on_do"])}
    return {**out, "existing": True} if not r.ran else out


def status(ask: str, checkpoints: DG.Checkpoints | None = None) -> dict | None:
    """Read an ask (thread snapshot): none → None. Same state / choice / result fields as before."""
    with (checkpoints or DG.default_checkpoints)(FLOW) as cp:
        snap, v = DG.peek(build(OwnerHooks(), cp), FLOW, ask)
    if snap.created_at is None:
        return None
    if v.get("status"):
        v["result"] = {"status": v["status"], "message": (v.get("detail") or "")[:300], "request_id": v.get("request_id", "")}
    return v


def verify_decide(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    """Read the thread snapshot: message_id matches, waiting / already pressed; then read the message back by id: exists, not deleted."""
    mid = result.get("message_id") or ""
    try:
        rec = status(result.get("ask_id") or "", _checkpoints(ctx)) or {}
    except Exception as e:  # broad catch is intentional -- unreadable snapshot: not a successful read-back
        rec = {"state": f"error:{type(e).__name__}"}
    on_disk = bool(mid) and rec.get("message_id") == mid and rec.get("state") in ("pending", "claimed", "pushing", "done")
    try:
        fs, _tg = getattr(ctx, "owner_decide_target", None) or alex_target()
        m = fs.get_message_raw(mid)
        seen = "ok" if (m and not m.get("deleted") and m.get("message_id", mid) == mid) else "missing"
    except Exception as e:
        seen = f"error:{type(e).__name__}"
    return on_disk and seen == "ok", {"ask_id": result.get("ask_id"), "message_id": mid, "state": rec.get("state"), "readback": seen}


# ---------------------------------------------------------------- buttons

TOASTS = {"bad": ("warning", "不认识的按钮"),
          "legacy": ("warning", "这是改版前发的旧拍板卡,已失效,没执行;要拍板请让调用方重发一张"),
          "missing": ("warning", "这张卡对应的拍板单找不到了,没执行"),
          "mismatch": ("warning", "这张卡对应的拍板单找不到了,没执行"),
          "dup-event": ("info", "这次点击已经处理过了")}


def _toast(kind: str, text: str) -> dict:
    return {"toast": {"type": kind, "content": text}}


def handle_action(value: dict, *, is_owner: bool, message_id: str, run, patch=None, now=time.time,
                  event_id: str = "", backlog=None, checkpoints: DG.Checkpoints | None = None):
    """Button callback → (callback response dict, job or None). run(capability id, params, request_id) → executor Outcome (executor built in the worker thread).
    Synchronously only reads the thread snapshot for the toast (within 3 s); the job's run_thread(resume, interrupt_id) is what claims -- thread lock + consuming this one interrupt,
    so double clicks / Feishu redelivery get ran=False and don't execute again. event_id = Feishu event header id (redeliveries of one click count once)."""
    if not str(value.get("ownerdecide") or "") or value.get("choice") not in {c.key for c in CHOICES}:
        return _toast(*TOASTS["bad"]), None
    if not is_owner:
        return _toast("error", f"无权限:只有 Alex 能拍板"), None
    ask, cps = str(value["ownerdecide"]), checkpoints or DG.default_checkpoints
    hooks = OwnerHooks(backlog=backlog, run=run, patcher=patch)
    try:
        with cps(FLOW) as cp:
            c = DG.judge_click(hooks, build(hooks, cp), value, message_id=message_id, event_id=event_id)
    except Exception as e:  # broad catch is intentional -- DB unreachable: don't execute this time
        return _toast("error", f"拍板单读不了({type(e).__name__}),这次没执行"), None
    if c.verdict in TOASTS:
        return _toast(*TOASTS[c.verdict]), None
    if c.verdict == "error":
        return _toast("error", f"拍板单读不了({c.values.get('error')}),这次没执行"), None
    if c.verdict == "handled":
        prev = _word(c.values.get("choice", "")) if c.values.get("choice") else c.values.get("state", "")
        return _toast("info", f"已经处理过了({prev})"), None

    def job() -> None:
        try:
            with cps(FLOW) as cp:
                DG.resume(hooks, build(hooks, cp), ask, c, value, message_id=message_id, event_id=event_id)
        except Exception as e:  # broad catch is intentional -- background thread: log; card unchanged so Alex can click again (pushing resumes from the receipt)
            log.warning("ask %s handling error: %s: %s", ask, type(e).__name__, str(e)[:200])
    if c.verdict == "continue" and not c.values.get("choice"):   # card sending didn't finish (sender process died): complete it, this click doesn't count
        return _toast("info", "卡片还在发送收尾,这次没执行;过几秒再点一次"), job
    if c.verdict == "continue":
        return _toast("info", f"上次点的「{_word(c.values['choice'])}」还没落结果,接着处理…"), job
    word = (f"正在把 {c.values.get('backlog')} 入队…" if c.values.get("on_do", "queue") == "queue" else "正在记下…") \
        if value["choice"] == "do" else f"正在记下「{_word('skip')}」…"
    return _toast("info", word), job
