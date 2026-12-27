# -*- coding: utf-8 -*-
"""Graph of one keepalive round (design: docs/design/idle-keepalive-graph.md; behaviour and cadence: idle-keepalive.md).

Order and branches of `keepalive.tick` / `_check` / `_renew_step` / `_assistant_step` / `_stale_step` are all here: node = one read or one write,
routing = named pure functions that look only at facts the nodes read. Read / write functions, cards and constants stay in keepalive (nodes call them via `K.<name>`).
No checkpoint: cross-round state is in the DB (draft.keepalive); steps that write to Muse still persist sent -> ask -> record result, and sent seen next round = unknown,
⛔ never rerun side effects by replaying the graph. Approval sheets use the shared subgraph approvalflow."""
from __future__ import annotations

import functools
import re
from datetime import datetime, timedelta
from typing import Any, TypedDict

from ..adapters import flowgraph as FG
from . import approvalflow as AF
from . import buyers as B
from . import keepalive as K
from . import keepalive_assistant as A
from . import publish as P
from .store import Conflict


def _app(state: type, entry: str, fns: tuple, *, name: str, ends: tuple = (), edges: tuple = (), branches: dict) -> Any:
    """ends = names of the nodes after which the graph finishes."""
    return FG.build(state, {f.__name__: f for f in fns}, entry=entry, name=name,
                    edges=[*edges, *((n, FG.END) for n in ends)], branches=branches)


# ================ one round (tick) ================

class TickState(TypedDict, total=False):
    store: Any
    deps: Any
    market: Any
    state_path: Any
    st: dict
    out: dict
    listed: bool


def _each(s: TickState, name: str, fn) -> None:
    """One step per item; a failing item doesn't block others (UnknownWrite lands here too: read the DB first, ⛔ never rerun)."""
    for it in s["store"].list("listed"):
        try:
            r = fn(it)
        except Conflict:
            r = "conflict"
        except Exception as e:
            r = f"error:{type(e).__name__}"
            print(f"⛔ keepalive {name} {it['id']} failed: {type(e).__name__}: {e}")
        if r:
            s["out"][f"{name}:{it['id']}"] = r


def look_listed(s: TickState) -> dict:
    listed = bool(s["store"].list("listed"))
    return {"listed": listed, "out": {}, "st": K.load_state(s["state_path"]) if listed else {}}


def cards(s: TickState) -> dict:
    _each(s, "cards", lambda it: K._flush(s["store"], it, s["deps"]))
    return {}


def status(s: TickState) -> dict:
    store, st, out = s["store"], s["st"], s["out"]
    try:
        out["status"] = K._check(store, store.list("listed"), st, s["deps"])
    except Exception as e:
        out["status"] = f"error:{type(e).__name__}"
        print(f"⛔ keepalive status check failed: {type(e).__name__}: {e}")
    finally:
        B.save_state(st, s["state_path"] or K._state_path())
    return {}


def sync(s: TickState) -> dict:
    _each(s, "sync", lambda it: K._sync_suggest(s["store"], it, s["deps"].now()) and "")
    return {}


def suggest_cards(s: TickState) -> dict:
    _each(s, "suggest_card", lambda it: K._send_suggest(s["store"], it, s["deps"]))
    return {}


def timeouts(s: TickState) -> dict:
    _each(s, "timeout", lambda it: K._timeouts(s["store"], it, s["deps"]))
    return {}


def prices(s: TickState) -> dict:
    _each(s, "price", lambda it: K._price_step(s["store"], it, s["deps"]))
    return {}


def assistants(s: TickState) -> dict:
    _each(s, "assistant", lambda it: K._assistant_step(s["store"], it, s["deps"]))
    return {}


def renews(s: TickState) -> dict:
    _each(s, "renew", lambda it: K._renew_step(s["store"], it, s["deps"]))
    return {}


def stales(s: TickState) -> dict:
    _each(s, "stale", lambda it: K._stale_step(s["store"], it, s["deps"], s["market"]))
    return {}


def last_cards(s: TickState) -> dict:
    """Send the cards written this round."""
    return cards(s)


def any_listed(s: TickState) -> str:
    return "go" if s.get("listed") else "empty"


def has_market(s: TickState) -> str:
    return "stale" if s.get("market") is not None else "no_market"


@functools.cache
def tick_graph() -> Any:
    seq = ("cards", "status", "sync", "suggest_cards", "timeouts", "prices", "assistants", "renews")
    return _app(TickState, "look_listed", (look_listed, cards, status, sync, suggest_cards, timeouts, prices, assistants,
                                           renews, stales, last_cards), name="idle-keepalive",
                edges=(*zip(seq, seq[1:]), ("stales", "last_cards")), ends=("last_cards",),
                branches={"look_listed": (any_listed, {"go": "cards", "empty": FG.END}),
                          "renews": (has_market, {"stale": "stales", "no_market": "last_cards"})})


def tick(store, deps, *, market=None, state_path=None) -> dict:
    return AF.isolated(tick_graph(), {"store": store, "deps": deps, "market": market, "state_path": state_path})


# ================ status check (read-only, one message asks a batch) ================

class CheckState(TypedDict, total=False):
    store: Any
    listed: list
    st: dict
    deps: Any
    now: datetime
    todo: list
    got: dict
    peek_error: str
    held: bool
    rid: str
    refs: list
    text: str
    sent: tuple
    out: str


def _not_now(now: datetime, st: dict) -> str:
    """Last message not fully read -> look back first (⛔ no new ask); else the hour / cadence forbids asking -> reason; "" = may look for something to ask."""
    pend = st.get("pending")
    if pend:
        return "gave_up" if now - K._iso(pend["at"]) > K.STATUS_WAIT else "peek"
    if not K._in_hours(now):
        return "quiet"
    if st.get("retry_at") and now < K._iso(st["retry_at"]):
        return "retry_later"
    if st.get("last_try") and now - K._iso(st["last_try"]) < K.VERIFY_GAP:
        return "recent"
    return ""


def check_look(s: CheckState) -> dict:
    now = s["deps"].now()
    if _not_now(now, s["st"]):          # no new ask this round: ⛔ don't parse items' reading times (one bad record would break look-back / expiry cleanup)
        return {"now": now}
    todo = sorted((it for it in s["listed"] if K.need_check(it, now)),
                  key=lambda it: (K._ka(it).get("status") or {}).get("at") or "")
    return {"now": now, "todo": todo}


def check_gate(s: CheckState) -> str:
    return _not_now(s["now"], s["st"]) or ("ask" if s["todo"] else "nothing_due")


def gave_up(s: CheckState) -> dict:
    s["st"].pop("pending", None)
    return {"out": "status_gave_up"}


def quiet(s: CheckState) -> dict:
    return {"out": "quiet_hours"}


def retry_later(s: CheckState) -> dict:
    return {"out": "retry_later"}


def not_due(s: CheckState) -> dict:
    return {"out": "not_due"}


def peek(s: CheckState) -> dict:
    pend = s["st"]["pending"]
    try:
        got = s["deps"].peek(pend["sent"], f"{pend['rid']}-pk{int(pend.get('polls', 0))}")
    except Exception as e:          # phone not driven (check-in window / held): look again next round
        return {"peek_error": type(e).__name__}
    pend["polls"] = int(pend.get("polls", 0)) + 1
    return {"got": got}


def after_peek(s: CheckState) -> str:
    if s.get("peek_error"):
        return "skip"
    got = s["got"]
    if got.get("found") and got.get("status") == "done" and not got.get("truncated"):
        return "reply"
    if got.get("status") == "approval" and not s["st"]["pending"].get("told"):
        return "approval"
    return "waiting"


def peek_skip(s: CheckState) -> dict:
    return {"out": f"status_peek_skip:{s['peek_error']}"}


def peek_reply(s: CheckState) -> dict:
    pend = s["st"].pop("pending")
    return {"out": K._on_status(s["store"], str(s["got"].get("reply", "")), pend["rid"], pend["refs"], s["deps"],
                                asked=pend["at"])}


def peek_approval(s: CheckState) -> dict:
    return {"out": "status_" + K._status_allow(s["deps"], s["st"]["pending"])}


def peek_waiting(s: CheckState) -> dict:
    return {"out": "status_waiting"}


def hold_check(s: CheckState) -> dict:
    return {"held": A.card_open(s["listed"], s["deps"], s["now"])}


def after_hold(s: CheckState) -> str:
    return "held" if s.get("held") else "send"


def held(s: CheckState) -> dict:
    return {"out": "approval_held"}


def ask_status(s: CheckState) -> dict:
    now = s["now"]
    items = s["todo"][:K.MAX_ITEMS]
    rid = f"idle-ka-{now.strftime('%Y%m%d%H%M')}"
    text = K.status_prompt(items, rid[-8:])      # month-day-hour-minute: a full batch of 8 still fits in 1500 chars
    return {"rid": rid, "text": text, "refs": [it["id"] for it in items], "sent": s["deps"].chat(text, rid)}


def after_ask(s: CheckState) -> str:
    status_, res, _ = s["sent"]
    if status_ == "failed":
        return "not_sent"
    rs = str(res.get("reply_status", ""))
    if status_ == "succeeded" and rs == "done" and not res.get("truncated"):
        return "reply"
    return "approval" if rs == "approval" else "pending"


def not_sent(s: CheckState) -> dict:          # not sent: retry after FAIL_GAP (rid per minute, new id)
    s["st"]["retry_at"] = (s["now"] + K.FAIL_GAP).isoformat()
    return {"out": f"status_failed:{s['sent'][2][:60]}"}


def _asked(s: CheckState) -> None:
    s["st"]["last_try"] = s["now"].isoformat()
    s["st"].pop("retry_at", None)


def _keep_pending(s: CheckState) -> str:
    """Incomplete / awaiting approval / unknown: a read-only message; look back over the next rounds (⛔ never resend the same message)."""
    _asked(s)
    s["st"]["pending"] = {"sent": s["text"], "rid": s["rid"], "at": s["now"].isoformat(), "polls": 0, "refs": s["refs"]}
    status_, res, _ = s["sent"]
    return f"status_pending:{status_}/{res.get('reply_status', '')}"


def answered(s: CheckState) -> dict:
    _asked(s)
    return {"out": K._on_status(s["store"], str(s["sent"][1].get("reply", "")), s["rid"], s["refs"], s["deps"],
                                asked=s["now"].isoformat())}


def pending(s: CheckState) -> dict:
    return {"out": _keep_pending(s)}


def pending_approval(s: CheckState) -> dict:
    out = _keep_pending(s)
    return {"out": out + "/" + K._status_allow(s["deps"], s["st"]["pending"])}


@functools.cache
def check_graph() -> Any:
    ends = ("gave_up", "quiet", "retry_later", "not_due", "peek_skip", "peek_reply", "peek_approval", "peek_waiting", "held",
            "not_sent", "answered", "pending", "pending_approval")
    return _app(CheckState, "check_look",
                (check_look, gave_up, quiet, retry_later, not_due, peek, peek_skip, peek_reply, peek_approval, peek_waiting,
                 hold_check, held, ask_status, not_sent, answered, pending, pending_approval),
                name="idle-keepalive-check", ends=ends,
                branches={"check_look": (check_gate, {"gave_up": "gave_up", "peek": "peek", "quiet": "quiet",
                                                      "retry_later": "retry_later", "recent": "not_due",
                                                      "nothing_due": "not_due", "ask": "hold_check"}),
                          "peek": (after_peek, {"skip": "peek_skip", "reply": "peek_reply", "approval": "peek_approval",
                                                "waiting": "peek_waiting"}),
                          "hold_check": (after_hold, {"held": "held", "send": "ask_status"}),
                          "ask_status": (after_ask, {"not_sent": "not_sent", "reply": "answered",
                                                     "approval": "pending_approval", "pending": "pending"})})


def check(store, listed: list[dict], st: dict, deps) -> str:
    return AF.isolated(check_graph(), {"store": store, "listed": listed, "st": st, "deps": deps})


# ================ renewal (write: persist first, then ask Muse) ================

class RenewState(TypedDict, total=False):
    store: Any
    it: dict
    deps: Any
    now: datetime
    ka: dict
    s: dict
    rn: dict
    held: bool
    sent: tuple
    decision: tuple
    out: str


def renew_look(s: RenewState) -> dict:
    ka = K._ka(s["it"])
    return {"now": s["deps"].now(), "ka": ka, "s": ka.get("status") or {}, "rn": dict(ka.get("renew") or {})}


def _period_blocked(s: RenewState) -> bool:
    """This period was already renewed / failed / unknown -> ⛔ never ask again (failed / unknown already told the owner); unknown / read-back timeout
    aren't released by the cooldown either; needs a new expiry or owner release."""
    rn, now = s["rn"], s["now"]
    per = s["s"].get("expires") or "noexp"
    same = rn.get("for") == per and per != "noexp"      # unreadable expiry has no "period" to compare; only the cooldown applies
    old = rn.get("for") or "noexp"
    stale = "noexp" in (per, old) or per <= old    # no expiry later than that period read = no proof of a new period (if that period was unreadable, nothing read proves anything)
    return rn.get("state") in ("failed", "unknown", "done", "cancelled") and not rn.get("released_at") and (
        same or now - K._iso(rn["at"]) < K.RENEW_COOLDOWN or (K._ambiguous(rn) and stale))


def renew_gate(s: RenewState) -> str:
    now, read, rn = s["now"], s["s"], s["rn"]
    st = rn.get("state")
    if st == "sent":                      # last round asked Muse without recording a result: ⛔ never resend
        return "crashed"
    ap = (s["ka"].get("assistant") or {}).get("pending") or {}
    if ap.get("state") == "claimed" and read.get("assistant") == "PENDING":
        return "answering"                # answered but the platform question is still pending (maybe awaiting the owner's approval): ⛔ no ordinary renewal at the same time
    if ap.get("state") in ("sent", "claimed", "unknown", "failed") and ap.get("sent_at") \
            and K._iso(read.get("asked") or read.get("at") or ap["sent_at"]) <= K._iso(ap["sent_at"]):
        return "answering"                # just answered the platform question (may have picked Renew): RENEW read before the answer is no longer used; wait for a new reading
    if st == "claimed" and K._in_hours(now):
        return "late"
    if st == "claimed" or not read.get("at") or now - K._iso(read["at"]) > K.CHECK_GAP or not K._in_hours(now):
        return "wait"                     # awaiting read-back / status too old (wait for the next check) / no waking the phone at night
    if not K.renew_due(read, now.astimezone(K.HOME_TZ).date()):
        return "cancel" if st == "todo" else "wait"
    if st == "todo":
        return "retry"
    return "wait" if _period_blocked(s) else "fresh"


def crashed(s: RenewState) -> dict:
    return {"out": K._renew_unknown(s["store"], s["it"], s["ka"], s["rn"], "叫 Muse 续期之后没记下结果(进程中断)")}


def idle(s: RenewState) -> dict:
    return {"out": ""}


def cancel(s: RenewState) -> dict:          # not sent last time and no longer needs renewal (sold / removed / expiry farther away): cancel, ⛔ never ask again
    rn = {**s["rn"], "state": "cancelled", "reason": f"最新状态 {s['s'].get('state')} 不用续期"}
    K._save(s["store"], s["it"], {**s["ka"], "renew": rn})
    return {"out": "renew_cancelled"}


def fresh_round(s: RenewState) -> dict:
    per = s["s"].get("expires") or "noexp"
    return {"rn": {"state": "todo", "tries": 0, "for": per, "old_expires": s["s"].get("expires"),
                   "round": K._round_no(s["rn"]) + 1}}


def retry_round(s: RenewState) -> dict:
    """Expiry changed on retry: period / read-back baseline follow the state at this send."""
    per = s["s"].get("expires") or "noexp"
    return {} if per == s["rn"].get("for") else {"rn": {**s["rn"], "for": per}}


def renew_hold(s: RenewState) -> dict:
    return {"held": A.card_open(s["store"].list("listed"), s["deps"], s["now"])}


def renew_held(s: RenewState) -> dict:
    return {"out": "approval_held"}


def claim_renew(s: RenewState) -> dict:
    """⛔ Persist state=sent first, then ask Muse."""
    rn, read = s["rn"], s["s"]
    tries = int(rn.get("tries", 0))
    # round = this item's renewal round (incremented each time, not by clock): renewing the same period again after cooldown / owner release needs a new request_id
    # (otherwise the executor replays the old receipt without sending); old records without round have no -r segment in rid, so no collision
    rid = f"idle-renew-{s['it']['id']}-{rn['for']}" + (f"-r{rn['round']}" if rn.get("round") else "") + f"-{tries}"
    # The read-back baseline follows the state **at this send** (on retry the state may have changed: first triggered by Renew but unsent, Renew gone on retry)
    rn = {**rn, "state": "sent", "rid": rid, "at": s["now"].isoformat(), "old_expires": read.get("expires"),
          "renew_seen": read.get("renew") is True}
    it = K._save(s["store"], s["it"], {**s["ka"], "renew": rn})
    return {"it": it, "ka": K._ka(it), "rn": rn}


def call_renew(s: RenewState) -> dict:
    return {"sent": s["deps"].chat(K.renew_prompt(s["it"]), s["rn"]["rid"])}


def _cannot_why(s: RenewState) -> str:
    _, res, _ = s["sent"]
    return P.said_cannot(str(res.get("reply", ""))) if str(res.get("reply_status", "")) == "done" else ""


def after_renew(s: RenewState) -> str:
    status_, res, _ = s["sent"]
    if status_ == "failed":                # executor explicitly didn't send: retry with a new request_id
        return "retry" if int(s["rn"].get("tries", 0)) + 1 < K.RENEW_TRIES else "give_up"
    if status_ != "succeeded":
        return "unknown"
    if _cannot_why(s):
        return "cannot"
    return "approval" if str(res.get("reply_status", "")) == "approval" else "claimed"


def renew_retry(s: RenewState) -> dict:
    rn = {**s["rn"], "state": "todo", "tries": int(s["rn"].get("tries", 0)) + 1, "last_error": s["sent"][2][:200]}
    K._save(s["store"], s["it"], {**s["ka"], "renew": rn})
    return {"out": "renew_retry"}


def renew_give_up(s: RenewState) -> dict:
    tries = int(s["rn"].get("tries", 0)) + 1
    rn = {**s["rn"], "state": "failed", "tries": tries, "reason": f"连续 {tries} 次没发出去:{s['sent'][2][:120]}"}
    K._save(s["store"], s["it"], {**s["ka"], "renew": rn}, K._renew_fail_notice(s["it"], rn))
    return {"out": "renew_failed"}


def renew_unknown(s: RenewState) -> dict:
    status_, _, msg = s["sent"]
    return {"out": K._renew_unknown(s["store"], s["it"], s["ka"], s["rn"],
                                    f"叫 Muse 续期的消息结果不明({status_}:{msg[:80]})")}


def renew_cannot(s: RenewState) -> dict:
    reply = str(s["sent"][1].get("reply", ""))
    rn = {**s["rn"], "state": "failed", "reply": reply[:600], "reason": f"Muse 说续不了:{_cannot_why(s)[:200]}"}
    K._save(s["store"], s["it"], {**s["ka"], "renew": rn}, K._renew_fail_notice(s["it"], rn))
    return {"out": "renew_cannot"}


def _claimed_rn(s: RenewState) -> dict:
    """Muse saying it renewed (or awaiting approval / incomplete) only counts as claimed: done only when a separate question reads the new expiry (_apply_status)."""
    reply, rs = str(s["sent"][1].get("reply", "")), str(s["sent"][1].get("reply_status", ""))
    claimed = K.parse_date(P.fields(reply).get("EXPIRES", "")) if rs == "done" else None
    return {**s["rn"], "state": "claimed", "reply": reply[:600], "reply_status": rs,
            "claimed_expires": claimed.isoformat() if claimed else None}


def renew_claimed(s: RenewState) -> dict:
    K._save(s["store"], s["it"], {**s["ka"], "renew": _claimed_rn(s)})
    return {"out": "renew_claimed"}


def renew_sheet(s: RenewState) -> dict:          # Muse awaits approval: verify the renewal sheet (title / current price) and tap it ourselves
    return {"decision": K.auto_allow(s["deps"], K.renew_expect(s["it"], s["s"]), f"{s['rn']['rid']}-ap")}


def after_renew_sheet(s: RenewState) -> str:
    d = s["decision"][0]
    if d == "deny":                       # sheet mismatched and deny was tapped: not renewed; red card asks the owner to look
        return "denied"
    return "passed" if d in ("allow", "none") else "ask"      # none = no sheet on screen any more (a later status check reads back the expiry)


def _sheet_note(s: dict, key: str, why: str) -> tuple[str, dict]:
    return (key, K._info_card(s["it"], "Muse 续期的审批要你看一眼", "blue",
                              f"Muse 要续期这条广告,在 MI 6 的 Meta AI App 里等批准,Gideon 这次没替你点:"
                              f"{why}\n请在手机上核对是续期这一条再点允许。批了之后 Gideon 会再查一次到期时间核对。"))


def _record_denied(s: dict, rn: dict, why: str) -> dict:
    rn = {**rn, "state": "failed", "reason": f"Muse 的续期审批单对不上,Gideon 点了拒绝:{why}"}
    K._save(s["store"], s["it"], {**s["ka"], "renew": rn}, K._renew_fail_notice(s["it"], rn))
    return {"out": "renew_denied"}


def renew_denied(s: RenewState) -> dict:
    d, why = s["decision"]
    return _record_denied(s, {**_claimed_rn(s), "approve": {"decision": d, "reason": why}}, why)


def renew_passed(s: RenewState) -> dict:
    d, why = s["decision"]
    K._save(s["store"], s["it"], {**s["ka"], "renew": {**_claimed_rn(s), "approve": {"decision": d, "reason": why}}})
    return {"out": "renew_claimed"}


def renew_ask(s: RenewState) -> dict:
    d, why = s["decision"]
    K._save(s["store"], s["it"], {**s["ka"], "renew": {**_claimed_rn(s), "approve": {"decision": d, "reason": why}}},
            _sheet_note(s, f"idle-ka:{s['it']['id']}:renewallow:{s['rn']['rid']}", why or d))
    return {"out": "renew_claimed"}


# -- late approval sheet: the renewal message didn't finish that round, the sheet may appear later --

def late_look(s: RenewState) -> dict:
    return {}


def late_gate(s: RenewState) -> str:
    """Within STATUS_WAIT, each round looks via muse.approve (it reads the screen itself; no sheet = none), at most STATUS_APPROVE_MAX times."""
    rn = s["rn"]
    if rn.get("reply_status") not in ("streaming", "timeout", "unmatched") or rn.get("approve"):
        return "wait"
    if rn.get("late_clicking"):                     # last round recorded "about to tap" without a result: unknown whether tapped, ⛔ no retry with a new id
        return "lost"
    if int(rn.get("late_tries", 0)) >= K.STATUS_APPROVE_MAX or s["now"] - K._iso(rn["at"]) > K.STATUS_WAIT:
        return "wait"
    read = s["s"]                                   # before tapping, check whether the latest reading still calls for renewal
    if read.get("state") in ("SOLD", "REMOVED"):
        return "gone"
    return "click" if K.renew_due(read, s["now"].astimezone(K.HOME_TZ).date()) else "wait"


def late_claim(s: RenewState) -> dict:
    """⛔ Persist "about to tap" (late_clicking = this request_id) first, then tap."""
    rn = s["rn"]
    tries = int(rn.get("late_tries", 0))
    rn = {**rn, "late_tries": tries + 1, "late_clicking": f"{rn['rid']}-apl{tries}"}
    it = K._save(s["store"], s["it"], {**s["ka"], "renew": rn})
    return {"it": it, "ka": K._ka(it), "rn": rn}


def _unclaimed(rn: dict) -> dict:
    return {k: v for k, v in rn.items() if k != "late_clicking"}


def late_click(s: RenewState) -> dict:
    # The late sheet may not be this item's (two renewals interleaved): on mismatch only don't tap, ⛔ don't deny
    expect = {**K.renew_expect(s["it"], s["s"]), "mismatch": "skip"}
    decision = K.auto_allow(s["deps"], expect, s["rn"]["late_clicking"])
    return {"decision": decision, "rn": _unclaimed(s["rn"])}


def late_lost(s: RenewState) -> dict:
    why = "上一轮点审批单没记下结果(进程中断)"
    rn = {**_unclaimed(s["rn"]), "approve": {"decision": "unknown", "reason": why, "late": True}}
    K._save(s["store"], s["it"], {**s["ka"], "renew": rn}, (f"idle-ka:{s['it']['id']}:renewallow:{rn['rid']}", K._info_card(
        s["it"], "Muse 续期的审批要你看一眼", "blue",
        f"{why},点没点上不知道,⛔ 不会再点。MI 6 的 Meta AI App 里如果还挂着续期审批单,请核对是续期这一条再点允许。"
        "Gideon 之后会再查一次到期时间核对。")))
    return {"out": "renew_late_unknown"}


def late_gone(s: RenewState) -> dict:
    """The renewal message didn't finish and this item was later read as sold / removed: ⛔ no tapping allow; tell the owner once (the sheet may still be on the phone)."""
    why = f"最新读到这条广告是 {s['s'].get('state')}"
    rn = {**s["rn"], "approve": {"decision": "skip", "reason": why, "late": True}}
    K._save(s["store"], s["it"], {**s["ka"], "renew": rn}, (f"idle-ka:{s['it']['id']}:renewgone:{rn.get('rid')}", K._info_card(
        s["it"], "续期审批单别点允许", "orange",
        f"Gideon 之前叫 Muse 续期这条广告,但{why},不该再续,Gideon 没点。MI 6 的 Meta AI App 里如果还挂着续期审批单,请点拒绝。")))
    return {"out": "renew_late_gone"}


def after_late(s: RenewState) -> str:
    d = s["decision"][0]
    more = s["rn"]["late_tries"] < K.STATUS_APPROVE_MAX
    if d == "none" or d == "failed" and more:      # not shown yet (or already tapped away) / tap failed this time: look again next round
        return "none"
    if d == "deny":
        return "denied"
    if d == "allow":
        return "allowed"
    return "other" if d == "skip" else "ask"      # skip = the sheet on screen may be another item's: tell once, our own still needs watching


def late_none(s: RenewState) -> dict:
    K._save(s["store"], s["it"], {**s["ka"], "renew": s["rn"]})
    return {"out": "renew_late_none"}


def _late_rn(s: RenewState) -> dict:
    d, why = s["decision"]
    return {**s["rn"], "approve": {"decision": d, "reason": why, "late": True}}


def late_denied(s: RenewState) -> dict:
    return _record_denied(s, _late_rn(s), s["decision"][1])


def late_allowed(s: RenewState) -> dict:
    K._save(s["store"], s["it"], {**s["ka"], "renew": _late_rn(s)})
    return {"out": f"renew_late_{s['decision'][0]}"}


def late_other(s: RenewState) -> dict:
    d, why = s["decision"]
    K._save(s["store"], s["it"], {**s["ka"], "renew": s["rn"]},
            _sheet_note(s, f"idle-ka:{s['it']['id']}:renewallow:{s['rn']['rid']}", why or d))
    return {"out": f"renew_late_{d}"}


def late_ask(s: RenewState) -> dict:
    d, why = s["decision"]
    K._save(s["store"], s["it"], {**s["ka"], "renew": _late_rn(s)},
            _sheet_note(s, f"idle-ka:{s['it']['id']}:renewallow:{s['rn']['rid']}", why or d))
    return {"out": f"renew_late_{d}"}


@functools.cache
def renew_graph() -> Any:
    ends = ("crashed", "idle", "cancel", "renew_held", "renew_retry", "renew_give_up", "renew_unknown", "renew_cannot",
            "renew_claimed", "renew_denied", "renew_passed", "renew_ask", "late_none", "late_denied", "late_allowed",
            "late_ask", "late_gone", "late_other", "late_lost")
    return _app(RenewState, "renew_look",
                (renew_look, crashed, idle, cancel, fresh_round, retry_round, renew_hold, renew_held, claim_renew, call_renew,
                 renew_retry, renew_give_up, renew_unknown, renew_cannot, renew_claimed, renew_sheet, renew_denied,
                 renew_passed, renew_ask, late_look, late_claim, late_click, late_none, late_denied, late_allowed,
                 late_ask, late_gone, late_other, late_lost),
                name="idle-keepalive-renew", ends=ends,
                edges=(("fresh_round", "renew_hold"), ("retry_round", "renew_hold"), ("claim_renew", "call_renew"),
                       ("late_claim", "late_click")),
                branches={"renew_look": (renew_gate, {"crashed": "crashed", "answering": "idle", "late": "late_look",
                                                      "wait": "idle", "cancel": "cancel", "retry": "retry_round",
                                                      "fresh": "fresh_round"}),
                          "late_look": (late_gate, {"wait": "idle", "lost": "late_lost", "gone": "late_gone",
                                                    "click": "late_claim"}),
                          "late_click": (after_late, {"none": "late_none", "denied": "late_denied",
                                                      "allowed": "late_allowed", "other": "late_other",
                                                     "ask": "late_ask"}),
                          "renew_hold": (after_hold, {"held": "renew_held", "send": "claim_renew"}),
                          "call_renew": (after_renew, {"retry": "renew_retry", "give_up": "renew_give_up",
                                                       "unknown": "renew_unknown", "cannot": "renew_cannot",
                                                       "approval": "renew_sheet", "claimed": "renew_claimed"}),
                          "renew_sheet": (after_renew_sheet, {"denied": "renew_denied", "passed": "renew_passed",
                                                              "ask": "renew_ask"})})


def renew(store, it: dict, deps) -> str:
    return AF.isolated(renew_graph(), {"store": store, "it": it, "deps": deps})


# ================ platform "Have you sold this item?": answered from the record ================

class AsstState(TypedDict, total=False):
    store: Any
    it: dict
    deps: Any
    now: datetime
    ka: dict
    a: dict
    p: dict
    held: bool
    sent: tuple
    out: str


def asst_look(s: AsstState) -> dict:
    ka = K._ka(s["it"])
    a = dict(ka.get("assistant") or {})
    return {"now": s["deps"].now(), "ka": ka, "a": a, "p": dict(a.get("pending") or {})}


def asst_gate(s: AsstState) -> str:
    """Asked again an hour after asking Muse and the platform question is still pending = the answer didn't go through (approval sheet expired / closed): read-back proves it failed, may ask again."""
    p = s["p"]
    if p.get("state") == "sent":          # last round asked Muse without recording a result: ⛔ never resend
        return "crashed"
    read = s["ka"].get("status") or {}
    if p.get("state") == "claimed" and read.get("state") == "ACTIVE" and read.get("assistant") == "PENDING" \
            and p.get("sent_at") and K._iso(read.get("asked") or read["at"]) - K._iso(p["sent_at"]) >= K.VERIFY_GAP:
        return "reask"
    return "judge"


def asst_crashed(s: AsstState) -> dict:
    return {"out": K._assistant_fail(s["store"], s["it"], s["ka"], s["p"], "叫 Muse 回答之后没记下结果(进程中断)", "unknown")}


def reask(s: AsstState) -> dict:
    return {"p": {**s["p"], "tries": int(s["p"].get("tries", 0)) + 1}}


def after_reask(s: AsstState) -> str:
    return "give_up" if s["p"]["tries"] >= K.ASSISTANT_TRIES else "again"


def reask_give_up(s: AsstState) -> dict:
    return {"out": K._assistant_fail(s["store"], s["it"], s["ka"], s["p"],
                                     f"叫了 {s['p']['tries']} 次,平台那条一直待答(多半是审批单过期了 / 没点「允许」)。")}


def reask_again(s: AsstState) -> dict:
    return {"p": {**s["p"], "state": "todo"}}


def judge(s: AsstState) -> dict:
    return {}


def asst_judge(s: AsstState) -> str:
    """Can it be answered from the record: needs a new reading after registration with the platform question read as pending; unclear goes to the owner, ⛔ no blind answer."""
    p, now = s["p"], s["now"]
    read = s["ka"].get("status") or {}
    if p.get("state") != "todo":
        return "none"
    late = now - K._iso(p["at"]) > K.ASSISTANT_WAIT
    if not read.get("at") or K._iso(read.get("asked") or read["at"]) <= K._iso(p["at"]):
        return "no_reading" if late else "none"                  # wait for the triggered check
    if read.get("state") == "ACTIVE" and not read.get("assistant"):     # platform question state not read (not stated / not recognized)
        return "unread" if late else "none"
    if read.get("state") == "ACTIVE" and read.get("assistant") == "NONE":
        return "clear"                                           # owner answered / platform withdrew it: ⛔ no more writes
    if read.get("state") != "ACTIVE":
        return "not_active"
    return "answer" if K._in_hours(now) else "none"              # no waking the phone at night


def asst_idle(s: AsstState) -> dict:
    return {"out": ""}


def _owner(s: AsstState, why: str) -> dict:
    return {"out": K._assistant_owner(s["store"], s["it"], s["ka"], s["p"], why)}


def owner_no_reading(s: AsstState) -> dict:
    return _owner(s, "登记后 24 小时内没读到这条广告的新状态,Gideon 没法按记录答。")


def owner_unread(s: AsstState) -> dict:
    return _owner(s, "登记后 24 小时内没读到平台提问是否还待答,Gideon 没法确认。")


def owner_not_active(s: AsstState) -> dict:
    return _owner(s, f"Gideon 库里这条广告在售,但 Muse 最新读到的状态是 {(s['ka'].get('status') or {}).get('state')}。")


def already_clear(s: AsstState) -> dict:
    p = {**s["p"], "state": "done", "reason": "登记后读到平台已没有待答的提问", "verified_at": s["ka"]["status"]["at"]}
    K._save(s["store"], s["it"], {**s["ka"], "assistant": {**s["a"], "pending": p}})
    return {"out": "assistant_already_clear"}


def asst_hold(s: AsstState) -> dict:          # an approval sheet is still on screen (any item's): ⛔ no new message
    return {"held": A.card_open(s["store"].list("listed"), s["deps"], s["now"])}


def asst_held(s: AsstState) -> dict:
    return {"out": "approval_held"}


def claim_answer(s: AsstState) -> dict:
    """⛔ Persist state=sent first, then ask Muse. rid carries the registration time: a new identical question 7 days later ⛔ must not reuse the old rid (the executor replays the old receipt)."""
    p, it, now = s["p"], s["it"], s["now"]
    tries = int(p.get("tries", 0))
    rid = f"idle-asst-{it['id']}-{p['sig'][:8]}-{re.sub(r'[^0-9]', '', p['at'])[:12]}-{tries}"
    text = B.app_safe(A.answer_prompt(it, K._asst_title(it), p))
    p = {**p, "state": "sent", "rid": rid, "sent_at": now.isoformat(), "text": text}
    it = K._save(s["store"], it, {**s["ka"], "assistant": {**s["a"], "pending": p}})
    return {"it": it, "ka": K._ka(it), "p": p}


def call_answer(s: AsstState) -> dict:
    return {"sent": s["deps"].chat(s["p"]["text"], s["p"]["rid"])}


def _asst_why(s: AsstState) -> str:
    _, res, _ = s["sent"]
    return P.said_cannot(str(res.get("reply", ""))) if str(res.get("reply_status", "")) == "done" else ""


def after_answer(s: AsstState) -> str:
    status_ = s["sent"][0]
    if status_ == "failed":                # executor explicitly didn't send: retry with a new request_id
        return "retry" if int(s["p"].get("tries", 0)) + 1 < K.ASSISTANT_TRIES else "give_up"
    if status_ != "succeeded":
        return "unknown"
    return "cannot" if _asst_why(s) else "claimed"


def answer_retry(s: AsstState) -> dict:
    p = {**s["p"], "state": "todo", "tries": int(s["p"].get("tries", 0)) + 1, "last_error": s["sent"][2][:200]}
    K._save(s["store"], s["it"], {**s["ka"], "assistant": {**s["a"], "pending": p}})
    return {"out": "assistant_retry"}


def answer_give_up(s: AsstState) -> dict:
    tries = int(s["p"].get("tries", 0)) + 1
    return {"out": K._assistant_fail(s["store"], s["it"], s["ka"], {**s["p"], "tries": tries},
                                     f"连续 {tries} 次没发出去:{s['sent'][2][:120]}")}


def answer_unknown(s: AsstState) -> dict:
    status_, _, msg = s["sent"]
    return {"out": K._assistant_fail(s["store"], s["it"], s["ka"], s["p"],
                                     f"叫 Muse 回答的消息结果不明({status_}:{msg[:80]})", "unknown")}


def answer_cannot(s: AsstState) -> dict:
    p = {**s["p"], "reply": str(s["sent"][1].get("reply", ""))[:600]}
    return {"out": K._assistant_fail(s["store"], s["it"], s["ka"], p, f"Muse 说答不了:{_asst_why(s)[:200]}")}


def answer_claimed(s: AsstState) -> dict:
    """Muse saying it answered (or awaiting approval / incomplete) only counts as claimed: done only when a separate question reads ASSISTANT: NONE (_assistant_readback)."""
    reply, rs = str(s["sent"][1].get("reply", "")), str(s["sent"][1].get("reply_status", ""))
    p = {**s["p"], "state": "claimed", "reply": reply[:600], "reply_status": rs}
    notes = []
    if rs == "approval":                  # Muse awaits approval: no matching automatic check category, ⛔ don't tap for the owner; ask them to look on the phone
        notes.append((f"idle-ka:{s['it']['id']}:asst-allow:{p['sig']}:{p.get('tries', 0)}", K._info_card(
            s["it"], "Muse 回平台提问的审批要你看一眼", "blue",
            "Gideon 叫 Muse 在 Messenger 里回 Marketplace Assistant「还没卖」,它在 MI 6 的 Meta AI App 里等批准,Gideon 没替你点。"
            "核对是回「没卖」(⛔ 不是标已售 / 删除)后,点审批单里的「允许」(不是输入框旁的发送键)。审批单会过期:"
            "过期了 Gideon 约 1 小时后再问,最多 3 次。")))
    K._save(s["store"], s["it"], {**s["ka"], "assistant": {**s["a"], "pending": p}}, *notes)
    return {"out": "assistant_claimed"}


@functools.cache
def assistant_graph() -> Any:
    ends = ("asst_crashed", "reask_give_up", "asst_idle", "owner_no_reading", "owner_unread", "owner_not_active",
            "already_clear", "asst_held", "answer_retry", "answer_give_up", "answer_unknown", "answer_cannot",
            "answer_claimed")
    return _app(AsstState, "asst_look",
                (asst_look, asst_crashed, reask, reask_give_up, reask_again, judge, asst_idle, owner_no_reading, owner_unread,
                 owner_not_active, already_clear, asst_hold, asst_held, claim_answer, call_answer, answer_retry,
                 answer_give_up, answer_unknown, answer_cannot, answer_claimed),
                name="idle-keepalive-assistant", ends=ends,
                edges=(("reask_again", "judge"), ("claim_answer", "call_answer")),
                branches={"asst_look": (asst_gate, {"crashed": "asst_crashed", "reask": "reask", "judge": "judge"}),
                          "reask": (after_reask, {"give_up": "reask_give_up", "again": "reask_again"}),
                          "judge": (asst_judge, {"none": "asst_idle", "no_reading": "owner_no_reading",
                                                 "unread": "owner_unread", "clear": "already_clear",
                                                 "not_active": "owner_not_active", "answer": "asst_hold"}),
                          "asst_hold": (after_hold, {"held": "asst_held", "send": "claim_answer"}),
                          "call_answer": (after_answer, {"retry": "answer_retry", "give_up": "answer_give_up",
                                                         "unknown": "answer_unknown", "cannot": "answer_cannot",
                                                         "claimed": "answer_claimed"})})


def assistant(store, it: dict, deps) -> str:
    return AF.isolated(assistant_graph(), {"store": store, "it": it, "deps": deps})


# ================ long without messages: price-drop suggestion (changed only if the owner taps) ================

class StaleState(TypedDict, total=False):
    store: Any
    it: dict
    deps: Any
    market: Any
    now: datetime
    ka: dict
    cur: float
    days: int
    mk: dict
    to: int
    orphans: list
    ask: dict
    out: str


def stale_look(s: StaleState) -> dict:
    return {"now": s["deps"].now(), "ka": K._ka(s["it"])}


def stale_gate(s: StaleState) -> str:
    """Continue only if live, reading fresh enough, no pending suggestion, and daytime."""
    now, ka = s["now"], s["ka"]
    if (ka.get("suggest") or {}).get("state") in ("asked", "approved") or not K._in_hours(now):
        return "skip"
    read = ka.get("status") or {}
    if read.get("state") != "ACTIVE" or now - K._iso(read["at"]) > 2 * K.CHECK_GAP:
        return "skip"                         # latest status isn't live / status too old (status checks keep failing): no suggestion
    return "quiet_long_enough"


def activity(s: StaleState) -> dict:
    last = K.last_activity(s["store"], s["it"])
    if last is None or s["now"] - last < timedelta(days=K.STALE_DAYS):
        return {}
    return {"days": (s["now"] - last).days, "cur": K.current_price(s["it"])}


def after_activity(s: StaleState) -> str:
    return "skip" if s.get("days") is None or s.get("cur") is None else "research"


def stale_idle(s: StaleState) -> dict:
    return {"out": ""}


def research(s: StaleState) -> dict:
    try:
        mk = {**s["market"](s["it"]), "fresh": True}
    except Exception as e:                # re-research failed: keep the pre-listing research and say so on the card
        r = s["it"].get("research") or {}
        mk = {"suggestion": r.get("suggestion") or {}, "comps": r.get("comps") or [], "at": r.get("at", ""),
              "fresh": False, "error": f"{type(e).__name__}: {e}"[:120]}
    mk = {k: mk.get(k) for k in ("suggestion", "at", "fresh", "error")} | {"comps": (mk.get("comps") or [])[:5]}
    return {"mk": mk, "to": K.suggest_price(s["cur"], B.floor_of(s["it"]), mk.get("suggestion"))}


def after_research(s: StaleState) -> str:
    return "at_floor" if s.get("to") is None else "suggest"


def at_floor(s: StaleState) -> dict:
    """Already at the floor: tell the owner once, look again after STALE_DAYS."""
    it, now, cur, mk = s["it"], s["now"], s["cur"], s["mk"]
    K._save(s["store"], it, {**s["ka"], "suggest": {"state": "at_floor", "at": now.isoformat(), "from": cur, "market": mk}},
            (f"idle-ka:{it['id']}:floor:{now.date().isoformat()}", K._info_card(
                it, "长期没人问,已到底价", "orange",
                f"已经 {s['days']} 天没人问;现价 C${K._money(cur)} 已到底价〔仅你可见〕,Gideon 不再建议降价。\n"
                + K._market_lines(mk) + "\n要撤下或换个说法告诉 gideon。")))
    return {"out": "at_floor"}


def orphan_asks(s: StaleState) -> dict:
    """A request was created last time but not recorded on the item (crash / Conflict): claim the request still awaiting the owner (including already-approved ones)."""
    known = set(s["ka"].get("asks") or [])
    where = f"t.item_id = {K.lit(s['it']['id'])} AND t.kind = {K.lit(K.KIND)} AND t.status IN ('pending', 'approved')"
    return {"orphans": [x for x in B.Asks.of(s["store"]).list(where) if x["id"] not in known]}


def after_orphans(s: StaleState) -> str:
    return "adopt" if s["orphans"] else "create"          # ⛔ with an orphan request, don't create a second one


def adopt_ask(s: StaleState) -> dict:
    a = s["orphans"][-1]
    return {"ask": a, "to": float(a["amount_cad"])}


def create_ask(s: StaleState) -> dict:
    cur, to = s["cur"], s["to"]
    a, _new = B.ask(s["store"], s["it"], kind=K.KIND, amount=to, summary=(
        f"Gideon suggests lowering the listing price from {K._money(cur)} to {to} CAD (no buyer messages for {s['days']} days, "
        f"{s['now'].date().isoformat()})"))   # dated: request keys are content-based, ⛔ a new suggestion with the same numbers must not collide with an old declined one
    return {"ask": a}


def record_suggest(s: StaleState) -> dict:
    a, to, cur = s["ask"], s["to"], s["cur"]
    sg = {"state": "asked", "ask": a["id"], "at": s["now"].isoformat(), "from": cur, "to": to, "days": s["days"],
          "market": s["mk"]}
    known = set(s["ka"].get("asks") or [])
    it = K._save(s["store"], s["it"], {**s["ka"], "suggest": sg, "asks": [*known, a["id"]][-20:]})
    return {"it": it}


def send_suggest(s: StaleState) -> dict:
    K._send_suggest(s["store"], s["it"], s["deps"])
    return {"out": f"suggest:{K._money(s['cur'])}->{K._money(s['to'])}"}


@functools.cache
def stale_graph() -> Any:
    return _app(StaleState, "stale_look",
                (stale_look, activity, stale_idle, research, at_floor, orphan_asks, adopt_ask, create_ask, record_suggest,
                 send_suggest),
                name="idle-keepalive-stale", ends=("stale_idle", "at_floor", "send_suggest"),
                edges=(("adopt_ask", "record_suggest"), ("create_ask", "record_suggest"), ("record_suggest", "send_suggest")),
                branches={"stale_look": (stale_gate, {"skip": "stale_idle", "quiet_long_enough": "activity"}),
                          "activity": (after_activity, {"skip": "stale_idle", "research": "research"}),
                          "research": (after_research, {"at_floor": "at_floor", "suggest": "orphan_asks"}),
                          "orphan_asks": (after_orphans, {"adopt": "adopt_ask", "create": "create_ask"})})


def stale(store, it: dict, deps, market) -> str:
    return AF.isolated(stale_graph(), {"store": store, "it": it, "deps": deps, "market": market})
