# -*- coding: utf-8 -*-
"""Generic decision node: every graph that waits for Alex's decision shares this, no more per-flow confirmation logic. Spec docs/design/decide-graph.md.

A node segment (the business graph merges `Decide.nodes()` / `branches()` / `edges()` into its own `FG.build`; entry is `record`):

    record (file, sending) → send (card; button payload = thread_id + wait round + object version) → wait (interrupt for Alex's tap)
    → recheck (re-read the object: version changed / closed / unreadable) → mark (pushing) → execute (side effect, request_id readback)
    → finish (store result, patch card) / again (failed before side effects: back to pending, new-round buttons, patch card) → wait

- **Claim** = `run_thread(resume=…, interrupt_id=…)`: thread lock + consuming that one interrupt (pending → claimed under the same lock);
  a second tap / Feishu redelivery gets ran=False (lock held = in progress; interrupt consumed = already handled). No "reclaim on timeout":
  if the handling process dies the lock is released and another tap resumes from the last checkpoint; re-entering execute after mark just reads back the executor receipt by the same request_id, without re-checking the object first.
- **Button labels and criteria share one source**: the `Hooks.choices` table feeds card buttons, hints, result card and toast; button values must be keys in it.
- The business only gives hooks (`Hooks`): how the card looks, how to send / patch it, how to re-read the object version, what a press executes. Side effects only via the executor (execute hook).

Card texts, notes, details and toasts stay Chinese by design: Alex reads them.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any, Protocol, TypedDict

log = logging.getLogger(__name__)

SEEN_EVENTS = 20                  # recent click event ids kept per thread (Feishu redeliveries count only once)
OK_STATUSES = ("succeeded", "skipped", "stale")          # definite result (done)
RETRY_STATUSES = ("failed", "rejected")                  # failed before side effects: back to pending, next tap uses a new request_id
#: Button keys wired into feishu-bot card callbacks → which app receives them (`services/feishu_bot/bot.py::handle_card_action` routes by it,
#: `services/feishu_bot/test_cardwire.py` keeps both sides consistent). Never send a card with buttons before wiring:
#: a card whose key is not listed sends its body without buttons and says so (a tap that does nothing and says "expired" is worse than no button).
WIRED_BUTTONS = {"caldiff": "elsa", "idle": "elsa", "mcpgw": "any", "capgap": "system", "ownerdecide": "system",
                 "coursechg": "system", "courseundo": "system", "courseclash": "any", "mailpick": "elsa", "topicask": "any",
                 "mcpconfirm": "system"}
UNWIRED_NOTE = "⚠️ 这张卡的按钮还没接上线,先不放按钮;要改请直接跟我说,或自己改。"


@dataclass(frozen=True)
class Choice:
    key: str            # button value (only these accepted)
    label: str          # text on the button = text quoted in hints / result card (same one)
    style: str = "default"


class DecideState(TypedDict, total=False):
    """Fields the decision nodes use (the business State inherits and adds its own). Flow fields only, no secrets."""
    ask: str            # decision id = thread business id
    version: str        # object version when the card was sent (compared on re-read)
    state: str          # sending / pending / claimed / pushing / done / unknown / rejected
    message_id: str
    sent: str           # ok / unknown / rejected
    wait: int           # button round currently awaited (in the button payload; going back to pending bumps it, so old card / redelivered taps don't match)
    attempts: int
    choice: str
    request_id: str     # idempotency key of this execution <flow>:<id>:<choice>:<attempts>
    events: list
    verdict: str        # recheck's conclusion (routing reads it)
    status: str         # execution result succeeded / skipped / stale / failed / rejected / unknown
    detail: str
    note: str           # note attached when buttons are resent


class SendRejected(Exception):
    """API explicitly rejected (not sent): the thread ends and the caller treats it as failed before side effects. Any other exception = outcome unknown."""


class Hooks(Protocol):
    flow: str
    button_key: str                        # key in the button value holding the id (the bot routes by it)
    choices: tuple[Choice, ...]

    def card(self, s: dict, buttons: list[dict], note: str) -> dict: ...
    def result_card(self, s: dict) -> dict: ...
    def send(self, s: dict, card: dict) -> str: ...                 # → message_id; SendRejected = not sent
    def patch(self, message_id: str, card: dict) -> None: ...
    def recheck(self, s: dict) -> tuple[str, str]: ...              # → (ok / changed / closed / unreadable, detail)
    def execute(self, s: dict) -> tuple[str, str]: ...              # → (execution result, detail); exception = outcome unknown


def label_of(hooks: Hooks, key: str) -> str:
    return next((c.label for c in hooks.choices if c.key == key), key)


def buttons(hooks: Hooks, s: dict) -> list[dict]:
    """Button payload = id + thread_id + wait round + object version + choice (labels and values both from hooks.choices)."""
    from .adapters import graphpg as GP
    tid = GP.thread_id(hooks.flow, s["ask"])
    return [{"tag": "button", "type": c.style, "text": {"tag": "plain_text", "content": c.label},
             "value": {hooks.button_key: s["ask"], "thread": tid, "wait": int(s.get("wait") or 1),
                       "ver": s.get("version", ""), "choice": c.key}} for c in hooks.choices]


def drop_empty_actions(card: Any) -> Any:
    """Drop action elements without buttons (buttons are emptied when unwired; Feishu may reject an empty actions element)."""
    if isinstance(card, dict):
        return {k: drop_empty_actions(v) for k, v in card.items()}
    if isinstance(card, list):
        return [drop_empty_actions(x) for x in card
                if not (isinstance(x, dict) and x.get("tag") == "action" and not x.get("actions"))]
    return card


class Decide:
    """One decision node segment (bound to one call's hooks); same graph structure for every flow using it.
    Node parameters are annotated dict (not DecideState): langgraph trims input fields by the first parameter's annotation, a subset would hide business fields (body / item id)."""

    def __init__(self, hooks: Hooks):
        self.h = hooks

    # ---- nodes ----
    def record(self, s: dict) -> dict:
        """File it: record sending (checkpoint = the ticket; visible on re-entry if the send reply was lost / the process died while sending)."""
        return {"state": "sending", "wait": 1, "attempts": 0, "events": [], "message_id": s.get("message_id", "")}

    def send(self, s: dict) -> dict:
        if s.get("message_id"):                      # re-entry: card already sent
            return {"sent": "ok", "state": "pending"}
        try:
            mid = self.h.send(dict(s), self._card(s, ""))
        except SendRejected as e:
            return {"sent": "rejected", "state": "rejected", "detail": str(e)[:300]}
        except Exception as e:  # broad catch on purpose — network / timeout: the card may have arrived, keep waiting (a tappable button proves it did)
            return {"sent": "unknown", "state": "pending", "detail": f"{type(e).__name__}: {str(e)[:200]}"}
        if not mid:
            return {"sent": "unknown", "state": "pending", "detail": "发送没返回 message_id"}
        return {"sent": "ok", "state": "pending", "message_id": mid}

    def wait(self, s: dict) -> dict:
        """Wait here for Alex's tap; the resume value is validated by `click` (choice in the table, round matches). No side effects before interrupt (the whole node re-runs on resume)."""
        from .adapters import flowgraph as FG
        v = FG.interrupt({"ask": s.get("ask"), "wait": int(s.get("wait") or 1), "version": s.get("version", "")})
        choice, n = str(v.get("choice") or ""), int(s.get("attempts") or 0) + 1
        ev = [e for e in [str(v.get("event") or "")] if e]
        return {"choice": choice, "attempts": n, "request_id": f"{self.h.flow}:{s.get('ask')}:{choice}:{n}",
                "events": (list(s.get("events") or []) + ev)[-SEEN_EVENTS:], "state": "claimed",
                "message_id": s.get("message_id") or str(v.get("message_id") or ""), "status": "", "detail": "", "note": ""}

    def recheck(self, s: dict) -> dict:
        """Re-read the business object before executing (item status / version); read only, safe to rerun."""
        try:
            verdict, detail = self.h.recheck(dict(s))
        except Exception as e:  # broad catch on purpose — unreadable = don't execute yet (before side effects), back to pending for Alex to tap again
            verdict, detail = "unreadable", f"读不了({type(e).__name__})"
        status = {"changed": "stale", "closed": "skipped", "unreadable": "failed"}.get(verdict, "")
        return {"verdict": verdict, "detail": detail, "status": status}

    def mark(self, s: dict) -> dict:
        """Record pushing before side effects (checkpoint): re-entering execute then only reads back by the same request_id, without re-reading the object."""
        return {"state": "pushing"}

    def execute(self, s: dict) -> dict:
        try:
            status, detail = self.h.execute(dict(s))
        except Exception as e:  # broad catch on purpose — executor not built / raised: unknown whether it ran
            status, detail = "unknown", f"执行异常 {type(e).__name__}"
        return {"status": status, "detail": detail}

    def finish(self, s: dict) -> dict:
        st = "done" if s.get("status") in OK_STATUSES else "unknown"
        self._patch(s, self.h.result_card({**s, "state": st}))
        return {"state": st}

    def again(self, s: dict) -> dict:
        """Failed before side effects: back to pending, patch the card with new-round buttons (old-round taps / redeliveries no longer match); if patching fails stay on the old round (old buttons still work)."""
        note = f"⚠️ 上次点「{label_of(self.h, s.get('choice', ''))}」没成:{(s.get('detail') or '')[:300]};可以再点"
        nxt = {**s, "wait": int(s.get("wait") or 1) + 1}
        ok = self._patch(s, self._card(nxt, note))
        return {"state": "pending", "note": note, "wait": nxt["wait"] if ok else int(s.get("wait") or 1)}

    def _card(self, s: dict, note: str) -> dict:
        """Card with buttons (same place for send and round change): button key not wired into feishu-bot → no buttons + note (never a dead tap)."""
        btns = buttons(self.h, s)
        if self.h.button_key not in WIRED_BUTTONS:
            log.warning("decision card %s: button key %s not wired into feishu-bot, card has no buttons", self.h.flow, self.h.button_key)
            btns, note = [], "\n".join(x for x in (note, UNWIRED_NOTE) if x)
        return drop_empty_actions(self.h.card(dict(s), btns, note))

    def _patch(self, s: dict, card: dict) -> bool:
        mid = s.get("message_id") or ""
        if not mid:
            return False
        try:
            return self.h.patch(mid, card) is not False     # a hook returning False also counts as not patched
        except Exception as e:  # broad catch on purpose — a failed patch doesn't affect the stored result
            log.warning("decision card patch failed %s: %s", mid, type(e).__name__)
            return False

    # ---- routes ----
    def sent_route(self, s: dict) -> str:
        return "rejected" if s.get("sent") == "rejected" else "wait"

    def recheck_route(self, s: dict) -> str:
        return {"ok": "go", "changed": "changed", "closed": "closed"}.get(s.get("verdict", ""), "unreadable")

    def execute_route(self, s: dict) -> str:
        st = s.get("status", "")
        return "done" if st in OK_STATUSES else ("retry" if st in RETRY_STATUSES else "unknown")

    # ---- merged into the business graph ----
    def nodes(self) -> dict[str, Callable]:
        return {"record": self.record, "send": self.send, "wait": self.wait, "recheck": self.recheck,
                "mark": self.mark, "execute": self.execute, "finish": self.finish, "again": self.again}

    def edges(self, end: str) -> list[tuple[str, str]]:
        return [("record", "send"), ("wait", "recheck"), ("mark", "execute"), ("again", "wait"), ("finish", end)]

    def branches(self, end: str) -> dict:
        return {"send": (self.sent_route, {"wait": "wait", "rejected": end}),
                "recheck": (self.recheck_route, {"go": "mark", "changed": "finish", "closed": "finish", "unreadable": "again"}),
                "execute": (self.execute_route, {"done": "finish", "retry": "again", "unknown": "finish"})}


# ---------------------------------------------------------------- button taps (synchronous claim check + background resume)

@dataclass
class Click:
    verdict: str        # ok / continue / handled / missing / mismatch / legacy / dup-event / bad
    values: dict
    interrupt_id: str = ""


def peek(app: Any, flow: str, ask: str) -> tuple[Any, dict]:
    """Read the thread snapshot (read only, no lock)."""
    from .adapters import flowgraph as FG
    snap = app.get_state(FG.thread_config(flow, ask))
    return snap, dict(snap.values or {})


def judge_click(hooks: Hooks, app: Any, value: dict, *, message_id: str = "", event_id: str = "") -> Click:
    """Synchronous check in the button callback (toast within 3 s): matches the current wait → ok (with interrupt id); thread half done and nobody running it → continue;
    otherwise → don't execute. The real claim is in `resume` (thread lock + consuming the interrupt); this only words the toast."""
    ask, choice = str(value.get(hooks.button_key) or ""), value.get("choice")
    if not ask or choice not in {c.key for c in hooks.choices}:
        return Click("bad", {})
    if "wait" not in value:
        return Click("legacy", {})
    from .adapters import flowgraph as FG
    from .adapters import graphpg as GP
    try:
        GP.thread_id(hooks.flow, ask)
    except GP.GraphPgError:
        return Click("missing", {})
    try:
        snap, vals = peek(app, hooks.flow, ask)
    except Exception as e:  # broad catch on purpose — DB unreadable: don't execute
        return Click("error", {"error": type(e).__name__})
    if snap.created_at is None:
        return Click("missing", {})
    try:
        why = FG.compat_problem(app, FG.thread_config(hooks.flow, ask))
    except Exception as e:  # broad catch on purpose — DB unreadable: don't execute
        return Click("error", {"error": type(e).__name__})
    if why:                                   # the wait node was renamed: the old card doesn't match this graph; don't report "handled" and finish silently
        log.error("decision card tap does not match the current graph: %s", why)
        return Click("error", {"error": "流程已改版、这张旧卡对不上了,别再点,已报给开发"})
    if message_id and vals.get("message_id") and vals["message_id"] != message_id:
        return Click("mismatch", vals)
    if event_id and event_id in (vals.get("events") or []):
        return Click("dup-event", vals)
    for it in snap.interrupts or ():
        w = getattr(it, "value", {}) or {}
        if int(w.get("wait") or 0) == int(value.get("wait") or 0) and w.get("version", "") == value.get("ver", ""):
            return Click("ok", vals, getattr(it, "id", ""))
    if snap.next and not snap.interrupts:
        return Click("continue", vals)
    return Click("handled", vals)


def resume(hooks: Hooks, app: Any, ask: str, click: Click, value: dict, *, message_id: str = "", event_id: str = "",
           extra: dict | None = None) -> Any:
    """Claim and continue (in a background job): ok → resume that one interrupt; continue → resume from the last checkpoint (process had died).
    Lock held / interrupt consumed → run_thread returns ran=False as is (never execute again)."""
    from .adapters import flowgraph as FG
    if click.verdict == "continue":
        # sending never finished (the process died inside send): a tappable button proves the card arrived, record its message_id so re-entering send won't send again
        upd = {"message_id": message_id} if message_id and not click.values.get("message_id") else None
        try:
            return FG.run_thread(app, hooks.flow, ask, update=upd)
        except FG.FlowError as e:
            if "is running elsewhere" in str(e):
                return None
            raise
    return FG.run_thread(app, hooks.flow, ask, interrupt_id=click.interrupt_id,
                         resume={**(extra or {}), "choice": value.get("choice"), "event": event_id, "message_id": message_id})


Checkpoints = Callable[[str], AbstractContextManager]


def default_checkpoints(flow: str) -> AbstractContextManager:
    from .adapters import flowgraph as FG
    return FG.pg_checkpointer(flow)


DROPPABLE = ("rejected", "refused")       # only threads that never sent (API rejected / refused before sending) may be deleted


def drop_thread(cp: Any, flow: str, ask: str, checkpoint_id: str | None = None) -> bool:
    """Delete a refused / unsent thread (so the same request_id can start anew after a fix; don't keep a forever-"rejected" thread). → whether it was deleted.
    Re-checked under the thread lock: the caller deletes after run_thread released it, and a concurrent round may have deleted the old thread, restarted and sent a new card
    → delete only if the latest checkpoint is still unsent (state ∈ DROPPABLE, no message_id) and equals the checkpoint_id the caller saw (compared if given);
    another process running it / no longer that refusal → leave it (deleting the new card's thread would make its tap "expired")."""
    from .adapters import flowgraph as FG
    cfg = FG.thread_config(flow, ask)
    tid = cfg["configurable"]["thread_id"]
    try:
        with cp.thread_lock(tid):
            tup = cp.get_tuple(cfg)
            if tup is None:
                if cp.status(tid) in ("done", "pruned"):
                    return False                        # tombstone: deleting would rerun the same id from scratch
                cp.forget(tid, any_status=True)
                return True
            vals = tup.checkpoint.get("channel_values") or {}
            cur = (tup.config.get("configurable") or {}).get("checkpoint_id")
            if (checkpoint_id and cur != checkpoint_id) or vals.get("state") not in DROPPABLE or vals.get("message_id"):
                log.info("decision thread %s is no longer that refusal (state=%s), not deleting", tid, vals.get("state"))
                return False
            cp.delete_thread(tid)
            cp.forget(tid, any_status=True)
            return True
    except FG.FlowError as e:
        if "is running elsewhere" in str(e):
            log.info("decision thread %s is running elsewhere, not deleting", tid)
            return False
        raise
