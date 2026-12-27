# -*- coding: utf-8 -*-
"""Decision threads for capability-gap proposals (manual: docs/design/capability-gap-flow.md): one gap, one PG thread
`capability-gap:<gap id>`, using the generic decision node `gideon.decidegraph` throughout (record → send → wait → recheck → mark → execute → finish / again).

- Sending: when the gapwatch main graph reaches "DM", `start` opens the thread, the system bot sends the proposal card with 确认执行 / 取消 buttons (table CHOICES),
  only once sent does gaps.json record proposed + proposal message id + today's proposal count, and the asker's thread gets "proposal DMed".
- Awaiting: a button (`handle_action`, forwarded by the bot's card callback) or text in the proposal thread (`reply`, forwarded after gaps.handle_reply judged confirm / no)
  both resume the same interrupt; thread lock + consuming the interrupt = only the first counts; double taps / redelivery / text plus button create just one backlog item.
- Filing = the execute hook: dedupe by the "gap id" in notes first (this flow's readback), then the only filing entry `filing.file(auto=True)` (reuse an existing item for the same thing), write gaps.json scheduled.
  Cannot file (DB down) = failed back to pending with a new round of buttons; another tap / reply dedupes by the same gap id, ⛔ never a second item.
- Proposals DMed as text before the redesign (gaps.json has proposed + proposal_mid, no thread): when Alex replies, `reply` first adopts them into a thread
  (record carries the original message_id, send does not resend) stopped at wait, then resumes.
- gaps.json remains the source of truth for gap state (the bot records / dedupes by it); the thread only tracks the "sent, awaiting decision" stretch."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from gideon import decidegraph as DG
from gideon.coord import filing

from . import gaps as G

log = logging.getLogger(__name__)

FLOW = "capability-gap"
BUTTON_KEY = "capgap"
#: Button table (labels and criteria live only here): card buttons, prompts and result cards read from it; the reply confirm words gaps.PROPOSAL_YES accept "确认执行" too
CHOICES = (DG.Choice("do", "确认执行", "primary"), DG.Choice("skip", "取消"))
MD_CHUNK = 1500                     # max characters per markdown block (split beyond it, ⛔ no truncation)
BL_ID_RE = re.compile(r"bl-[0-9a-f]{8}")
#: Checkpoint factory: None = NAS PG (production); test fixtures (conftest) inject in-memory checkpoints
CHECKPOINTS: Callable | None = None


def checkpoints(flow: str = FLOW):
    return (CHECKPOINTS or DG.default_checkpoints)(flow)


def word(key: str) -> str:
    return next((c.label for c in CHOICES if c.key == key), key)


def version_of(plan: dict | None) -> str:
    """The "decision version" of a proposal: hash of its content (a changed proposal voids old cards)."""
    return hashlib.sha256(json.dumps(plan or {}, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]


def system_fs() -> Any:
    """The "Gideon system" bot client (sends / edits the proposal card). Production; test fixtures swap in a fake."""
    from gideon import notifycat
    from gideon.connectors.feishu import Feishu, load_secret
    b = notifycat.load().bots["system"]
    return Feishu(app_id=b.app_id, secret_fn=lambda: load_secret(b.secret_name))


def _chunks(text: str) -> list[str]:
    out, cur = [], ""
    for ln in (text or "").split("\n"):
        if cur and len(cur) + 1 + len(ln) > MD_CHUNK:
            out.append(cur)
            cur = ""
        cur = f"{cur}\n{ln}" if cur else ln
    return [c for c in [*out, cur] if c.strip()] or [" "]


def _card(s: dict, tail: list[dict], color: str) -> dict:
    """Old card structure (schema 2.0 takes no action, as ownerdecide); body = the proposal text assembled by gapwatch.compose."""
    els = [{"tag": "markdown", "content": c} for c in _chunks(s.get("text") or "")]
    return {"config": {"wide_screen_mode": True, "update_multi": True},
            "header": {"title": {"tag": "plain_text", "content": f"能力缺口方案 {s.get('ask', '')}"}, "template": color},
            "elements": els + tail}


def proposal_card(s: dict, buttons: list[dict], note: str = "") -> dict:
    tail = ([{"tag": "markdown", "content": note[:MD_CHUNK]}] if note else []) + [{"tag": "action", "actions": buttons}]
    return _card(s, tail, "orange")


def result_head(s: dict) -> str:
    """One-line result (shared by result card and text reply, with gap id and real status)."""
    gid, st, detail, choice = s.get("ask", ""), s.get("status", ""), s.get("detail") or "", s.get("choice", "")
    if st == "succeeded" and choice == "do" and not BL_ID_RE.fullmatch(detail):      # deduped onto an existing item: say so as is
        return f"{detail}(缺口 {gid})做好并部署后我会在这个话题里告诉你。"
    if st == "succeeded" and choice == "do":
        return f"已排期 {detail}(缺口 {gid},自动派给 gideon-dev 实现)。做好并部署后我会在这个话题里告诉你。"
    if st == "succeeded":
        return f"好的,这个不做了(缺口 {gid} 已记为 dropped,{G.DROP_COOLDOWN_DAYS} 天内同类不再提)。"
    if st in ("stale", "skipped"):
        return f"这次没执行:{detail}"
    return f"缺口 {gid} {'建排期' if choice == 'do' else '记不做'}的结果不明({detail[:120]}),⛔ 别再回 / 再点,我核对后告诉你。"


def result_card(s: dict) -> dict:
    ok = s.get("status") == "succeeded"
    color = ("green" if s.get("choice") == "do" else "grey") if ok else "yellow"
    return _card(s, [{"tag": "markdown", "content": f"**{'✅ ' if ok else '⚠️ '}{result_head(s)}**"}], color)


class State(DG.DecideState, total=False):
    text: str           # proposal card body (gapwatch.compose)
    plan: dict          # proposal (written to gaps.json after sending; version = its hash)
    legacy: bool        # thread adopted from a pre-redesign text DM (no button card)


@dataclass
class GapHooks:
    """Decision hooks of this flow (one instance per call). st = directory of gaps.json; sending uses sys_fs + target + fs (asker's thread),
    execution uses bl_factory; said = the text of this reply (edits after confirm / words of a no); patcher(message_id, card) edits cards with the system bot by default."""
    st: Path
    sys_fs: Any = None
    target: tuple | None = None           # (recipient id, id_type): from gapwatch.alex_target
    fs: Any = None                        # Elsa: replies "proposal DMed" in the asker's thread (optional step)
    bl_factory: Callable | None = None
    patcher: Callable | None = None
    said: str = ""
    note: str = ""                        # edits after the confirm word (written into item notes)
    textonly: str = ""                    # message id of a pre-redesign text DM: not a card, editing it is a no-op (resent cards are edited as usual)
    now: float = field(default_factory=time.time)
    flow: str = FLOW
    button_key: str = BUTTON_KEY
    choices: tuple = CHOICES

    def card(self, s: dict, buttons: list[dict], note: str) -> dict:
        if not s.get("text") and s.get("legacy"):      # adopted old threads stored no body: ⛔ no blank redraw on a new round either
            s = {**s, "text": _legacy_text(self.st, s["ask"])}
        return proposal_card(s, buttons, note)

    def result_card(self, s: dict) -> dict:
        return result_card(s)

    def send(self, s: dict, card: dict) -> str:
        """Send the proposal card; only once sent (has message_id) record proposed + today's count, then say a line in the asker's thread.
        - Raises (API rejected / network / no token): gaps.json stays new (next round re-proposes and resends; the send key `gap-<gap id>` is deduped by Feishu for 1 hour,
          so no extra card if it did arrive), this thread ends as "not sent" and gapwatch drops it (⛔ never stuck in unknown).
        - No message_id read back: outcome unknown, record unknown (⛔ do not leave new and resend) with proposal / sender — if the card did arrive Alex can still tap it (recheck accepts unknown)."""
        gid = s["ask"]
        if self.sys_fs is None or not self.target:
            raise DG.SendRejected("no system bot / recipient, proposal card not sent")
        try:
            r = self.sys_fs.send_card(self.target[0], card, key=f"gap-{gid}", id_type=self.target[1])
        except Exception as e:  # broad catch on purpose — cannot send / unsure: leave new, resend next round with the same key (deduped), ⛔ marking unknown would jam it
            # Remember the proposal sent this time (sent_plan): next round resend it unchanged, ⛔ do not re-propose — if this one did arrive, dedupe returns the old card,
            # and the proposal version on its buttons must match the new thread to be tappable
            self._mark(gid, sent_plan=s.get("plan") or {}, send_error=f"{type(e).__name__}"[:80])
            raise DG.SendRejected(f"proposal card not sent: {type(e).__name__}: {str(e)[:160]}") from None
        mid = (r or {}).get("message_id") or ""
        if not mid:
            self._mark(gid, status="unknown", plan=s.get("plan") or {}, proposal_by="system", proposed_at=self.now)
            return ""
        try:
            settle_sent(self.st, gid, mid, s.get("plan") or {}, self.now)
        except Exception as e:  # broad catch on purpose — card already sent: return message_id so the thread remembers; next start records it from the thread (⛔ do not treat as unsent)
            log.warning("gap %s proposal card sent, writing gaps.json failed: %s", gid, type(e).__name__)
            return mid
        g = G.load(self.st)["gaps"].get(gid) or {}
        notify_source(self.fs, g, "你问的这个我还不会,已把补能力的方案私信给 Alex(「Gideon 系统」机器人)。做好后会回到这里告诉你。", "dm")
        return mid

    def _mark(self, gid: str, **kw) -> None:
        with G.txn(self.st) as d:
            if gid in d["gaps"]:
                d["gaps"][gid].update(kw)

    def patch(self, message_id: str, card: dict) -> None:
        """Edit resent copies of the card too. Cards moving to a new button round: edit copies only if the original changed (else the thread stays on the old round and copies keep old buttons);
        result cards (no buttons): edit copies even if the original cannot be changed."""
        retry = any(e.get("tag") == "action" and e.get("actions") for e in card.get("elements") or ())
        if retry:
            self._patch_one(message_id, card)
        copies = done = 0
        for g in G.load(self.st)["gaps"].values():
            if message_id == g.get("proposal_mid"):
                for other in g.get("resent_mids") or ():
                    copies += 1
                    try:
                        self._patch_one(other, card)
                        done += 1
                    except Exception as e:  # broad catch on purpose — optional step
                        log.warning("editing resent gap card failed %s", type(e).__name__)
        if retry and message_id == self.textonly and copies and not done:      # buttons exist only on copies: none edited = no new round
            raise RuntimeError("card edit failed")
        if not retry:
            self._patch_one(message_id, card)

    def _patch_one(self, message_id: str, card: dict) -> None:
        if message_id and message_id == self.textonly:
            return
        if self.patcher is not None:
            if self.patcher(message_id, card) is False:
                raise RuntimeError("card edit failed")
            return
        fs = system_fs()
        if fs is None:
            raise RuntimeError("no card edit function")
        fs.update_card(message_id, card)

    def recheck(self, s: dict) -> tuple[str, str]:
        """Re-read gaps.json before execution: still awaiting approval (proposed / send outcome unknown but the card is tappable) and proposal unchanged → ok; already filed / declined → closed."""
        g = G.load(self.st)["gaps"].get(s.get("ask", ""))
        if g is None:
            return "closed", f"缺口 {s.get('ask')} 找不到了"
        if g.get("status") not in ("proposed", "unknown"):
            return "closed", G.why_not_taken(on_proposal=True, ambiguous=False, changed=False, word_ok=True, gap=g)
        if version_of(g.get("plan")) != s.get("version"):
            return "changed", f"缺口 {g['id']} 的方案在发卡后改过,请看最新的方案再定"
        return "ok", ""

    def execute(self, s: dict) -> tuple[str, str]:
        """Reached only after mark(pushing); re-entry (process died) still dedupes by gap id first (`gaps.schedule`), ⛔ never a second item.
        Filing raises = failed back to pending (dedupe makes retrying safe)."""
        gid = s["ask"]
        if s.get("choice") != "do":
            with G.txn(self.st) as d:
                g = d["gaps"][gid]
                g["status"], g["dropped_at"] = "dropped", self.now
                g["drop_reply"] = (self.said or f"按钮「{word('skip')}」")[:100]
            return "succeeded", ""
        try:
            if self.note:
                self._mark(gid, owner_note=self.note[:500])
            it = G.schedule(G.load(self.st)["gaps"][gid], self.bl_factory(), request_id=s.get("request_id", ""))
        except Exception as e:  # broad catch on purpose — DB down / filing raised: dedupe by gap id makes retry safe → failed back to pending
            return "failed", f"{type(e).__name__}: {str(e)[:120]}"
        try:           # only count the row in the DB carrying the gap id: notes merged into an old item may still be only in the local outbox (the overlay read on retry does not count)
            read = getattr(self.bl_factory(), "read_back", None)
            got = read(it.id) if read else it
            landed = got is not None and (read is None or filing.tagged(got, f"gap {gid}")
                                          and (got.auto or not getattr(it, "auto", False)))     # auto-dispatch must be in the DB too
        except Exception:  # broad catch on purpose — unreadable = not in the DB
            landed = False
        if not landed:
            return "failed", f"单子 {it.id} 里这次的方案还没写进排期库,稍后再点一次"
        try:
            with G.txn(self.st) as d:
                g = d["gaps"][gid]
                g.update(status="scheduled", backlog_id=it.id, scheduled_at=self.now)
                if not g.get("proposal_mid") and s.get("message_id"):    # send outcome unknown, then tapped: record the proposal thread (progress is reported there)
                    g.update(proposal_mid=s["message_id"], proposal_by="system")
        except Exception as e:  # broad catch on purpose — item filed, write-back failed: another tap / reply dedupes by gap id and records it (⛔ unknown would leave nobody to reconcile)
            return "failed", f"排期 {it.id} 已建,写回缺口状态失败({type(e).__name__}),再点一次补记"
        return "succeeded", filing.reused_text(it) or it.id


def settle_sent(st: Path, gid: str, mid: str, plan: dict, now: float) -> bool:
    """Proposal card sent: gaps.json records proposed + proposal thread id + today's count (once, only while still new / unknown). → whether recorded this time."""
    with G.txn(st) as d:
        g = d["gaps"].get(gid)
        if g is None or g.get("status") not in ("new", "unknown"):
            return False
        g.update(status="proposed", proposal_mid=mid, proposal_by="system", plan=plan, proposed_at=now)
        g.pop("sent_plan", None)
        G.day_used(d, now)["proposals"] += 1
        return True


def notify_source(fs, g: dict, text: str, tag: str) -> None:
    """Say a line in the source thread (the question in Elsa); optional step, failure does not affect the sent proposal."""
    if fs is None or not g.get("message_id"):
        return
    try:
        fs.reply_text(g["message_id"], text, key=f"gap-{g['id']}-{tag}")
    except Exception as e:  # broad catch on purpose — optional step
        log.warning("%s:source-notice-failed:%s", g.get("id"), type(e).__name__)


def build(hooks: GapHooks, cp: Any) -> Any:
    from gideon.adapters import flowgraph as FG
    d = DG.Decide(hooks)
    return FG.build(State, d.nodes(), entry="record", edges=d.edges(FG.END), branches=d.branches(FG.END),
                    checkpointer=cp, name=FLOW)


# ---------------------------------------------------------------- start the thread (the gapwatch main graph's "DM" node)

def start(hooks: GapHooks, gid: str, plan: dict, text: str) -> dict:
    """Start the decision thread: send the proposal card and stop at wait. → thread state (sent = ok / unknown / rejected; message_id).
    The gap already has a thread (process died while sending last round) → run_thread continues; send sees message_id and does not resend."""
    from gideon.adapters import flowgraph as FG
    init = {"ask": gid, "plan": plan, "text": text, "version": version_of(plan)}
    with checkpoints(FLOW) as cp:
        app = build(hooks, cp)
        snap, cur = DG.peek(app, FLOW, gid)
        if snap.created_at is not None and not snap.next and cur.get("state") == "rejected":
            DG.drop_thread(cp, FLOW, gid)          # left over from a failed send whose drop also failed: drop and restart (⛔ getting the old "rejected" every round)
        v = FG.run_thread(app, FLOW, gid, init).values
    if v.get("message_id") and v.get("state") != "rejected":
        settle_sent(hooks.st, gid, v["message_id"], v.get("plan") or plan, hooks.now)   # card sent but not recorded last time: record (no-op if recorded)
    return v


def resend(st: Path, gid: str, fs, reply_to: str) -> bool:
    """Send the proposal card again unchanged (when their text was not recognised; same ask id, same button round, whichever is tapped executes once)."""
    from gideon.adapters import flowgraph as FG
    hooks = GapHooks(st=st)
    try:
        with checkpoints(FLOW) as cp:
            app = build(hooks, cp)
            snap, s = DG.peek(app, FLOW, gid)
            g = G.load(st)["gaps"].get(gid) or {}
            if snap.created_at is None and g.get("status") == "proposed" and g.get("proposal_mid") and hasattr(fs, "reply_card"):
                _adopt(app, g)      # pre-redesign text proposal nobody answered: adopt into a thread first so card buttons work
                snap, s = DG.peek(app, FLOW, gid)
        if snap.created_at is None or not snap.interrupts or not hasattr(fs, "reply_card"):
            return False
        text = s.get("text") or (_legacy_text(st, gid) if s.get("legacy") else "")
        if not text:
            return False      # ⛔ never send a blank card that can approve
        card = hooks.card({**s, "text": text}, DG.buttons(hooks, s), s.get("note", ""))
        mid = (fs.reply_card(reply_to, card, key=f"gap-{gid}-{reply_to}", in_thread=True) or {}).get("message_id") or ""
    except (FG.FlowError, OSError, RuntimeError, ValueError, KeyError) as e:     # cannot resend: the original card is still in the thread
        log.warning("gap %s proposal card resend failed %s", gid, type(e).__name__)
        return False
    if not mid:
        return False
    with G.txn(st) as d:
        g = d["gaps"].get(gid)
        if g is not None:
            g["resent_mids"] = [*(g.get("resent_mids") or []), mid][-5:]
    return True


def _adopt(app: Any, g: dict) -> None:
    """A proposal DMed as text before the redesign → start a thread stopped at wait (with the original message id, send does not resend)."""
    from gideon.adapters import flowgraph as FG
    FG.run_thread(app, FLOW, g["id"], {"ask": g["id"], "plan": g.get("plan") or {}, "legacy": True,
                                      "version": version_of(g.get("plan")), "message_id": g.get("proposal_mid", "")})


def _legacy_text(st: Path, gid: str) -> str:
    """Adopted pre-redesign threads stored no proposal body: assemble one from the gap record (they must see what they approve)."""
    g = G.load(st)["gaps"].get(gid) or {}
    if not g.get("missing"):
        return ""
    plan = g.get("plan") or {}
    return "\n".join(x for x in (f"【能力缺口方案 {gid}】", f"原话:{g.get('original', '')}", f"缺什么:{g['missing']}",
                                 f"方案:{plan.get('title', '')} {plan.get('summary', '')}".rstrip() if plan.get("title") else "",
                                 "完整方案见这个话题里之前那条。") if x)


# ---------------------------------------------------------------- text replies (forwarded after gaps.handle_reply judged)

def _no_card(message_id: str, card: dict) -> bool:
    return True


def reply(st: Path, g: dict, choice: str, bl_factory, *, now: float, said: str = "", note: str = "", event: str = "") -> str:
    """Alex replied confirm / no in the proposal thread → resume the decision thread → reply with the real result (with gap id).
    Pre-redesign text proposals have no thread: adopt first (record carries the original message_id, no resend) stopped at wait, then resume."""
    from gideon.adapters import flowgraph as FG
    gid = g["id"]
    hooks = GapHooks(st=st, bl_factory=bl_factory, now=now, said=said, note=note)
    try:
        with checkpoints(FLOW) as cp:
            app = build(hooks, cp)
            snap, cur = DG.peek(app, FLOW, gid)
            if snap.created_at is None or cur.get("legacy"):
                hooks.textonly = g.get("proposal_mid", "")      # no card to edit for a text DM (⛔ do not call the card API with that message id)
                if not g.get("resent_mids"):
                    hooks.patcher = _no_card
            if snap.created_at is None:
                _adopt(app, g)
            elif snap.next and not snap.interrupts:     # process died mid-run last time (e.g. after sending): run on to the waiting point first (like the button's continue)
                FG.run_thread(app, FLOW, gid, update=None if cur.get("message_id") else {"message_id": g.get("proposal_mid", "")})
            r = FG.run_thread(app, FLOW, gid, resume={"choice": choice, "event": event, "message_id": ""})
    except FG.FlowError as e:
        if "is running elsewhere" in str(e):                # the button side (or a previous reply) is processing: ⛔ do not say "not filed" (it may be filing)
            return f"缺口 {gid} 正在处理上一次的回复 / 点击,结果会写在方案卡上,不用再回。"
        return f"拍板单读不了(FlowError),缺口 {gid} 还在待批准、没建排期;稍后再回一次。"
    except Exception as e:  # broad catch on purpose — checkpoint DB unreachable / thread broken: not executed this time, say so
        return f"拍板单读不了({type(e).__name__}),缺口 {gid} 还在待批准、没建排期;稍后再回一次。"
    v = r.values
    if not r.ran:
        if r.status == "running":
            return f"缺口 {gid} 正在处理上一次的回复 / 点击,结果会写在方案卡上,不用再回。"
        done_do = v.get("status") == "succeeded" and v.get("choice") == "do"
        cur = G.load(st)["gaps"].get(gid) or g
        return G.why_not_taken(on_proposal=True, ambiguous=False, changed=False, word_ok=True,
                               gap={**cur, "status": "scheduled" if done_do else cur.get("status"),
                                    "backlog_id": cur.get("backlog_id") or
                                    (m.group(0) if done_do and (m := BL_ID_RE.search(str(v.get("detail") or ""))) else "")})
    if v.get("state") == "pending":            # again: failed before side effects, back to waiting
        return f"建排期失败({v.get('detail') or '?'}),缺口 {gid} 仍待批准,请点方案卡上的「{word('do')}」重试。"
    return result_head(v)


# ---------------------------------------------------------------- button taps (forwarded by bot.handle_card_action)

TOASTS = {"bad": ("warning", "不认识的按钮"),
          "legacy": ("warning", "这张方案卡是旧版的,已失效;请在方案话题里回字"),
          "missing": ("warning", "这张卡对应的缺口找不到了,没执行"),
          "mismatch": ("warning", "这张卡对应的缺口找不到了,没执行"),
          "dup-event": ("info", "这次点击已经处理过了")}


def _toast(kind: str, text: str) -> dict:
    return {"toast": {"type": kind, "content": text}}


def _backlog():
    from gideon.dev.backlog import Backlog
    return Backlog()


def handle_action(value: dict, *, is_owner: bool, message_id: str, st: Path, patch=None, event_id: str = "",
                  bl_factory=None, now=time.time):
    """Button callback → (callback response, job or None). Alex only; synchronous read-only snapshot for the toast (within 3 s), the job claims via run_thread(resume, interrupt_id)."""
    if not str(value.get(BUTTON_KEY) or "") or value.get("choice") not in {c.key for c in CHOICES}:
        return _toast(*TOASTS["bad"]), None
    if not is_owner:
        return _toast("error", "无权限:只有 Alex 能批准能力缺口方案"), None
    gid = str(value[BUTTON_KEY])
    hooks = GapHooks(st=st, bl_factory=bl_factory or _backlog, patcher=patch, now=now() if callable(now) else now)
    if message_id in ((G.load(st)["gaps"].get(gid) or {}).get("resent_mids") or ()):     # a resent card: edit it, ⛔ do not judge it "mismatched"
        clicked, message_id = message_id, ""
    else:
        clicked = ""
    try:
        with checkpoints(FLOW) as cp:
            c = DG.judge_click(hooks, build(hooks, cp), value, message_id=message_id, event_id=event_id)
    except Exception as e:  # broad catch on purpose — DB down: do not execute this time
        return _toast("error", f"拍板单读不了({type(e).__name__}),这次没执行"), None
    if c.verdict in TOASTS:
        return _toast(*TOASTS[c.verdict]), None
    if c.verdict == "error":
        return _toast("error", f"拍板单读不了({c.values.get('error')}),这次没执行"), None
    if c.verdict == "handled":
        return _toast("info", f"已经处理过了({word(c.values.get('choice', '')) or c.values.get('state', '')})"), None

    def job() -> None:
        try:
            if c.values.get("legacy"):
                hooks.textonly = c.values.get("message_id", "")
            with checkpoints(FLOW) as cp:
                DG.resume(hooks, build(hooks, cp), gid, c, value, message_id=message_id, event_id=event_id)
                _snap, s = DG.peek(build(hooks, cp), FLOW, gid)
            if clicked and s.get("state") in ("done", "unknown"):
                hooks.patch(clicked, result_card(s))
        except Exception as e:  # broad catch on purpose — background thread: log; the card is unchanged and Alex can tap again
            log.warning("capability gap %s decision handling failed: %s: %s", gid, type(e).__name__, str(e)[:200])
    if c.verdict == "continue" and not c.values.get("choice"):
        return _toast("info", "方案卡还在发送收尾,这次没执行;过几秒再点一次"), job
    if c.verdict == "continue":
        return _toast("info", f"上次点的「{word(c.values['choice'])}」还没落结果,接着处理…"), job
    return _toast("info", "正在建排期…" if value["choice"] == "do" else f"正在记下「{word('skip')}」…"), job


def drop(gid: str) -> None:
    """Drop a thread that never sent (next round starts afresh for the same gap; decidegraph.drop_thread)."""
    with checkpoints(FLOW) as cp:
        DG.drop_thread(cp, FLOW, gid)
