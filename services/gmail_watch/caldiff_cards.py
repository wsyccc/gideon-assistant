# -*- coding: utf-8 -*-
"""Mail schedule-change confirm card = one thread of the generic decision node `gideon.decidegraph` (replaces the old file state machine).

Thread `caldiff:<proposal id>` (NAS PG checkpoints): record → send (Elsa DMs Alex) → wait (for a click) → recheck (expired?) → mark (pushing)
→ execute (re-check each item before writing + write the family calendar via the executor, request_id = each action's rid in the proposal, read back; written ones go to the shared handled ledger own_cal)
  → finish (patch result card) / again.
- The button table `CHOICES` is the only one (card with actions: confirm write / ignore; card with questions only: got it).
- Claim = run_thread(resume, interrupt_id) (thread lock + consumes this one interrupt): double clicks / redelivery give ran=False, never executed again;
  a process dying mid calendar write → at feishu-bot startup `recover` continues from the last checkpoint (re-enters execute; actions with receipts are replayed by the original rid, never redone).
- Clicking an old-format card (button value without wait) only answers that the card is obsolete.
Docs: docs/design/gmail-caldiff-flow.md. Card, toast and result texts are Chinese by design.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from gideon import decidegraph as DG

from services.gmail_watch import caldiff as CD

log = logging.getLogger(__name__)

FLOW = "caldiff"
KEY = "caldiff"
#: Button table (the only source of wording and criteria): writable actions → confirm / cancel; questions only → ack
CHOICES = (DG.Choice("confirm", "✅ 确认写入日历", "primary"), DG.Choice("cancel", "❌ 忽略", "danger"),
           DG.Choice("ack", "✓ 知道了"))
ACTION_KEYS, QUESTION_KEYS = ("confirm", "cancel"), ("ack",)
LATE_PATCH_DELAYS = (30.0, 120.0, 600.0)  # immediate result-card retry still failed: retry these times in the background (without occupying feishu-bot's single worker thread)
#: Checkpointer factory: None = NAS PG (production); tests inject an in-memory one
CHECKPOINTS: Callable | None = None


def checkpoints(flow: str = FLOW):
    return (CHECKPOINTS or DG.default_checkpoints)(flow)


class State(DG.DecideState, total=False):
    prop: dict           # proposal (actions / questions / source mail computed by caldiff_flow)


def _late_patch(patch: Callable, mid: str, card: dict, delays=LATE_PATCH_DELAYS, sleep=time.sleep) -> bool:
    for d in delays:
        sleep(d)
        try:
            if patch(mid, card) is not False:
                return True
        except Exception:  # deliberately broad -- background card patch, on failure go to the next attempt
            pass
    log.warning("calendar-confirm result card still failing after %d retries %s", len(delays), mid)
    return False


def _spawn_late_patch(patch: Callable, mid: str, card: dict) -> None:
    threading.Thread(target=_late_patch, args=(patch, mid, card), daemon=True, name="caldiff-late-patch").start()


@dataclass
class CardHooks:
    """decidegraph hooks. All external actions are injected: send card (Elsa), patch card, executor (as the clicking Alex), today, now."""
    sender: Callable[[dict, str], str] | None = None        # (card, send key) → message_id; definitely not sent raises CD.PreSendError / api error
    patcher: Callable[[str, dict], Any] | None = None
    executor: Any = None                                    # Executor or a function returning it (only built in execute)
    kind: str = "feishu"
    pid: str = ""
    today_fn: Callable[[], date | None] = CD._vancouver_today
    now_fn: Callable[[], float] = time.time
    heartbeat: Callable | None = None
    patch_delays: tuple = CD.PATCH_RETRY_DELAYS
    sleep: Callable = time.sleep
    late_patch: Callable | None = None                      # (patch, mid, card) → background patch; None = start a daemon thread
    flow: str = FLOW
    button_key: str = KEY
    choices: tuple = field(default=CHOICES)
    own_ledger: Callable | None = None                      # shared handled ledger (no args → context manager); None = the real one, open_ledger
    _final: Any = field(default=None, init=False, repr=False)   # last terminal result card (only its failure is patched in the background)

    # ---- cards ----
    def card(self, s: dict, buttons: list[dict], note: str) -> dict:
        prop = s.get("prop") or {}
        keep = ACTION_KEYS if prop.get("actions") else QUESTION_KEYS
        return CD.confirm_card(prop, [b for b in buttons if b["value"].get("choice") in keep], note)

    def result_card(self, s: dict) -> dict:
        prop = s.get("prop") or {}
        if s.get("verdict") == "closed":
            card = CD.result_card(prop, "expired")
        elif s.get("choice") in ("cancel", "ack"):
            card = CD.result_card(prop, "cancelled")
        else:
            card = CD.result_card(prop, *outcome(s))
        self._final = card
        return card

    def send(self, s: dict, card: dict) -> str:
        if self.sender is None:
            raise DG.SendRejected("no card-sending channel")
        try:
            return self.sender(card, f"caldiff:{s['ask']}")
        except CD.PreSendError as e:                       # fetching credentials / token: definitely not sent → thread dropped, gmail-watch redoes it next round
            raise DG.SendRejected(f"preparation before sending the card failed: {e}") from None
        except Exception as e:
            if getattr(e, "api", False):                   # API refused (not sent)
                raise DG.SendRejected(f"confirm card rejected: {type(e).__name__}: {str(e)[:120]}") from None
            raise                                          # network / timeout: unknown outcome, decidegraph still waits (never resend)

    def patch(self, message_id: str, card: dict) -> bool:
        if self.patcher is None:
            return False
        if CD._patch_with_retry(self.patcher, message_id, card, delays=self.patch_delays, sleep=self.sleep):
            return True
        if card is not self._final:        # the next-round button card of "again": returning False stays in the old round, never patch later (the rounds would not match)
            return False
        try:
            (self.late_patch or _spawn_late_patch)(self.patcher, message_id, card)
        except Exception:  # deliberately broad -- failing to start the patcher does not affect the stored result
            pass
        return False

    # ---- re-read / execute ----
    def recheck(self, s: dict) -> tuple[str, str]:
        prop = s.get("prop") or {}
        if self.now_fn() > float(prop.get("expires_ts") or 0):
            return "closed", "这条日程确认已过期,未改动日历"
        return "ok", ""

    def execute(self, s: dict) -> tuple[str, str]:
        prop = s.get("prop") or {}
        if s.get("choice") in ("cancel", "ack"):
            return "succeeded", ""
        if not prop.get("actions"):
            return "skipped", "这条没有可自动执行的日历修改"
        try:
            ex = self.executor() if callable(self.executor) else self.executor
        except Exception as e:  # deliberately broad -- executor not built: before side effects, back to pending so Alex can click again (buttons still there)
            return "failed", f"执行器初始化失败:{type(e).__name__}"
        if s.get("message_id") and self.patcher is not None:
            try:
                self.patcher(s["message_id"], CD.result_card(prop, "running"))
            except Exception:  # deliberately broad -- failing to patch the "writing" card does not block the write
                pass
        overall, results = CD._execute_proposal(prop, ex, kind=self.kind, pid=self.pid,
                                                today_fn=self.today_fn, heartbeat=self.heartbeat)
        record_own(prop, results, self.own_ledger)
        status = {"done": "succeeded", "unknown": "unknown"}.get(overall, "stale")   # a failed item = terminal (as before), the card states why per item
        return status, json.dumps({"overall": overall, "results": results}, ensure_ascii=False)


_OWN_OP = {"cancel": "cancel", "move": "move", "add": "create"}
OWN_LOCK_S = 5.0                                  # max wait for the handled-ledger lock when recording own_cal (the result card should change soon after the click)


def own_rows(prop: dict, results: list[dict]) -> list[dict]:
    """Successfully written (succeeded) items of the confirm card → own_cal rows of the shared handled ledger: conversation calendar / schedule diff later treat them as "our change".
    Which day: cancel / move use the original occurrence (one session missing that day is our change), add uses the new date; unknown / failed / blocked ones are not recorded (not changed)."""
    by_rid = {str(a.get("rid") or ""): a for a in prop.get("actions") or ()}
    rows = []
    for r in results or ():
        a = by_rid.get(str(r.get("rid") or ""))
        if a is None or r.get("status") != "succeeded":
            continue
        p = a.get("params") or {}
        op = _OWN_OP.get(str(a.get("op") or ""), "update")
        when = str(a.get("expected_start") or "") if op in ("cancel", "move") else ""
        if not when:
            when = str(p.get("date") or p.get("start") or "")
            if op == "create" and p.get("date") and p.get("start") and len(str(p["start"])) <= 5 and not p.get("all_day"):
                when = f"{p['date']}T{p['start']}"                # an all-day start is a placeholder 00:00, never record it as a midnight timed item
        new_day = str(p.get("start") or "")[:10] if op == "move" else ""
        rows.append({"rid": str(a["rid"]), "op": op, "day": when[:10], "start": when if len(when) > 10 else "",
                     "summary": str(a.get("label") or a.get("cap") or "")[:200], "uid": str(p.get("uid") or ""),
                     "source": f"日程确认卡:{str(prop.get('subject') or '')[:100]}",
                     **({"new_day": new_day} if new_day and new_day != when[:10] else {})})
    return rows


def record_own(prop: dict, results: list[dict], ledger_open: Callable | None = None) -> int:
    """Record written items in the shared handled ledger (deduped by request_id: a crash-recovery replay records nothing twice). A failure is only logged --
    the calendar is written and the result card still changes; a failed record never marks the write failed (at most the schedule diff asks once more). → number recorded."""
    rows = own_rows(prop, results)
    if not rows:
        return 0
    try:
        if ledger_open is None:
            from gideon.msgentry import ledger as L

            def ledger_open():                             # short lock wait: the result card / in-flight heartbeat must not stall 30 s on bookkeeping
                return L.open_ledger(timeout_s=OWN_LOCK_S)
        with ledger_open() as lg:
            for r in rows:
                lg.add_own(by="caldiff", matter="", **r)
    except Exception as e:  # deliberately broad -- ledger lock busy / write failed does not block the result card
        log.warning("caldiff own_cal record of the calendar write failed (result unaffected): %s", type(e).__name__)
        return 0
    return len(rows)


def outcome(s: dict) -> tuple[str, list[dict]]:
    """(overall status, per-item results) that execute stored in detail; execution error (detail not JSON) → unknown."""
    try:
        d = json.loads(s.get("detail") or "")
        return str(d.get("overall") or "unknown"), list(d.get("results") or [])
    except (ValueError, AttributeError):
        return ("unknown" if s.get("status") == "unknown" else "failed"), []


# ---------------------------------------------------------------- threads

def build(hooks: CardHooks, cp: Any) -> Any:
    from gideon.adapters import flowgraph as FG
    d = DG.Decide(hooks)
    return FG.build(State, d.nodes(), entry="record", edges=d.edges(FG.END), branches=d.branches(FG.END),
                    checkpointer=cp, name=FLOW)


def version_of(prop: dict) -> str:
    raw = json.dumps([prop.get("actions"), prop.get("questions"), prop.get("nonce")], ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:10]


def existing(pid: str) -> str:
    """State of this mail's confirm-card thread → none (none / last round not sent) / sent (sent, including clicked) / unknown (send result unknown or process died mid-send, never resend)."""
    from gideon.adapters import flowgraph as FG
    with checkpoints() as cp:
        snap, cur = DG.peek(build(CardHooks(), cp), FLOW, pid)
        if snap.created_at is None:
            gone = cp.status(FG.thread_config(FLOW, pid)["configurable"]["thread_id"]) in ("done", "pruned")
            return "sent" if gone else "none"
    if cur.get("state") == "rejected" and not snap.next:
        return "none"
    if cur.get("state") == "sending" or cur.get("sent") == "unknown":
        return "unknown"
    return "sent"


def start(hooks: CardHooks, prop: dict) -> dict:
    """Start the thread: send the card and stop at wait. A thread with the same proposal id exists → run_thread returns it as is (never a second send); one not sent last round (rejected) is dropped and restarted.
    → {ask, state, sent, message_id, detail, new}."""
    from gideon.adapters import flowgraph as FG
    ask = prop["id"]
    with checkpoints() as cp:
        app = build(hooks, cp)
        snap, cur = DG.peek(app, FLOW, ask)
        if snap.created_at is not None and not snap.next and cur.get("state") == "rejected":
            DG.drop_thread(cp, FLOW, ask)
        elif snap.next and "send" in snap.next:    # process died mid-send: unknown whether it went out → never resend by resuming
            return {"ask": ask, "state": "sending", "sent": "unknown", "message_id": "", "detail": "上次发卡中途中断", "new": False}
        r = FG.run_thread(app, FLOW, ask, {"ask": ask, "prop": prop, "version": version_of(prop)})
        v = r.values
        if v.get("state") == "rejected":
            DG.drop_thread(cp, FLOW, ask)          # not sent: drop the thread, gmail-watch restarts the same proposal id next round
    return {"ask": ask, "state": v.get("state", ""), "sent": v.get("sent", ""), "message_id": v.get("message_id", ""),
            "detail": v.get("detail", ""), "new": r.ran}


def recover(hooks: CardHooks) -> int:
    """At feishu-bot startup: threads clicked whose process died midway (has next, no interrupt, not sending) continue from the last checkpoint.
    On re-entering execute, actions with receipts are replayed by the original rid (the executor never redoes them); ones another process holds are skipped. → number continued."""
    from gideon.adapters import flowgraph as FG
    n = 0
    with checkpoints() as cp:
        app = build(hooks, cp)
        for tid in cp.open_threads(FLOW):
            ask = tid.split(":", 1)[1]
            try:
                snap, cur = DG.peek(app, FLOW, ask)
                if not snap.next or snap.interrupts or "send" in snap.next or cur.get("state") in ("sending", ""):
                    continue
                if FG.run_thread(app, FLOW, ask).ran:
                    n += 1
            except Exception as e:  # deliberately broad -- isolate one item (incl. another process holding the lock), do not block the rest
                log.warning("caldiff recovery of %s failed: %s", ask, type(e).__name__)
    return n


# ---------------------------------------------------------------- button clicks (forwarded from the feishu-bot card callback)

def _toast(kind: str, text: str) -> dict:
    return {"toast": {"type": kind, "content": text}}


TOASTS = {"bad": ("warning", "不认识的按钮"),
          "legacy": ("warning", "这张是旧版日程确认卡,已失效(没改动日历);要改就在话题里回 Elsa"),
          "missing": ("warning", "这条日程确认已失效或不存在"),
          "mismatch": ("warning", "这张旧卡片已失效(已有新版确认卡),请查看最新卡片"),
          "dup-event": ("info", "这次点击已经处理过了")}
DOING = {"confirm": "正在写入家庭日历…", "cancel": "好的,忽略(未改动家庭日历)", "ack": "好的"}


def handle_action(value: dict, *, is_owner: bool, message_id: str, hooks: CardHooks, event_id: str = "", wrap=None):
    """Button callback → (callback response, job or None). Alex only; a read-only snapshot for the toast (Feishu's 3 s), the job claims via run_thread(resume, interrupt_id).
    wrap(ask) = context around the job (feishu-bot's in-flight marker, yields a heartbeat; prevents a code swap mid-write)."""
    if not is_owner:
        return _toast("error", "无权限:只有 Alex 能确认家庭日历改动"), None
    ask = str(value.get(KEY) or "").strip()
    if not ask:
        return _toast(*TOASTS["bad"]), None
    if "wait" not in value:
        return _toast(*TOASTS["legacy"]), None
    try:
        with checkpoints() as cp:
            c = DG.judge_click(hooks, build(hooks, cp), value, message_id=message_id, event_id=event_id)
    except Exception as e:  # deliberately broad -- store unreachable: not executed this time
        return _toast("error", f"日程确认单读不了({type(e).__name__}),这次没执行"), None
    if c.verdict in TOASTS:
        return _toast(*TOASTS[c.verdict]), None
    if c.verdict == "error":
        return _toast("error", f"日程确认单读不了({c.values.get('error')}),这次没执行"), None
    if c.verdict == "handled":
        return _toast("info", "这条已经处理过了,不会重复写入"), None

    def job() -> None:
        try:
            with (wrap(ask) if wrap is not None else contextlib.nullcontext()) as hb:
                if callable(hb):
                    hooks.heartbeat = hb
                with checkpoints() as cp:
                    DG.resume(hooks, build(hooks, cp), ask, c, value, message_id=message_id, event_id=event_id)
        except Exception as e:  # deliberately broad -- background thread: log it, card unchanged, Alex can click again (continues from the checkpoint)
            log.warning("caldiff %s handling failed: %s: %s", ask, type(e).__name__, str(e)[:200])
    if c.verdict == "continue" and not c.values.get("choice"):
        return _toast("info", "卡片还在发送收尾,这次没执行;过几秒再点一次"), job
    if c.verdict == "continue":
        return _toast("info", f"上次点的「{DG.label_of(hooks, c.values['choice'])}」还没落结果,接着处理…"), job
    return _toast("info", DOING.get(str(value.get("choice")), "正在处理…")), job


# ---------------------------------------------------------------- production

def real_hooks(*, real: bool = False) -> CardHooks:
    """For gmail-watch card sending (Elsa DMs Alex; a dev session without real defaults to dry-run with no network, judged by send_card_real)."""
    return CardHooks(sender=lambda card, key: CD.send_card_real(card, key, real=real))


def start_real(prop: dict, *, real: bool = False) -> dict:
    return start(real_hooks(real=real), prop)
