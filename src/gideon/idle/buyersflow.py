# -*- coding: utf-8 -*-
"""The graph of one buyer round (design: docs/design/idle-buyers-graph.md; behaviour: idle-buyers.md / idle-relay-approval.md).

The order and branches of `buyers.tick` / `_relays` / `_approval` / `_after_allow` / `_inbox` / `_rules` all live here: node = one read or one write,
route = a named pure function looking only at facts the node read back. Read / write functions, cards and constants stay in buyers (nodes call them via `B.<name>`).
No checkpointer: cross-round state is in the DB (idle_ask.relay) and state files; steps sent to Muse still record sent / approving first → call → record the result,
and a next round seeing no recorded result treats it as unknown, ⛔ never rerunning side effects via the graph. Approval sheets go through the shared subgraph approvalflow.
Card reasons and messages to the owner stay Chinese by design."""
from __future__ import annotations

import functools
from datetime import datetime
from typing import Any, TypedDict

from ..adapters import flowgraph as FG
from . import approvalflow as AF
from . import buyers as B
from . import keepalive_assistant as A
from . import publish as P


def _app(state: type, entry: str, fns: tuple, *, name: str, ends: tuple = (), edges: tuple = (), branches: dict) -> Any:
    """ends = names of nodes that finish the run."""
    return FG.build(state, {f.__name__: f for f in fns}, entry=entry, name=name,
                    edges=[*edges, *((n, FG.END) for n in ends)], branches=branches)


# ================ one round (tick) ================

class TickState(TypedDict, total=False):
    store: Any
    deps: Any
    state_path: Any
    asks: Any
    st: dict
    listed: list
    out: dict


def _persist(s: TickState):
    def persist() -> None:   # save mid-round (queue saved on enqueue / dequeue, not lost if the process dies before tick end)
        B.save_state(s["st"], s["state_path"])
    return persist


def _step(s: TickState, name: str, fn) -> dict:
    """One failing step doesn't drag down the others (UnknownWrite too: read the DB next time, ⛔ no rerun)."""
    try:
        r = fn()
        if r:
            s["out"][name] = r
    except Exception as e:
        s["out"][name] = f"error:{type(e).__name__}"
        print(f"⛔ buyer chat {name} failed: {type(e).__name__}: {e}")
    return {}


def begin(s: TickState) -> dict:
    return {"asks": B.Asks.of(s["store"]), "st": B.load_state(s["state_path"]), "out": {},
            "listed": s["store"].list("listed")}


def cards(s: TickState) -> dict:
    return _step(s, "cards", lambda: B._ensure_cards(s["store"], s["asks"], s["deps"]))


def reconcile(s: TickState) -> dict:
    return _step(s, "reconcile", lambda: B._reconcile(s["store"], s["asks"], s["deps"]))


def rules(s: TickState) -> dict:
    deps = s["deps"]
    return _step(s, "rules", lambda: "rules_held" if B.price_sheet_open(s["asks"], deps.now())
                 else B._rules(s["st"], deps, lambda: A.card_open(s["listed"], deps, deps.now())))


def relay(s: TickState) -> dict:          # fresh query (ones reconciliation just made todo are relayed this round)
    return _step(s, "relay", lambda: B._relays(s["store"], s["asks"], s["deps"]))


def sales(s: TickState) -> dict:
    store, asks, deps = s["store"], s["asks"], s["deps"]
    return _step(s, "sales", lambda: ",".join(filter(None, (B._sale_followup(store, asks, a, deps) for a in asks.list(
        "t.kind = 'mark_sold' AND t.status = 'approved' AND t.relay->>'state' IN ('done', 'failed', 'unknown') "
        "AND NOT t.relay ? 'sale_card'")))))


def inbox(s: TickState) -> dict:
    return _step(s, "inbox", lambda: "inbox_held" if B.price_sheet_open(s["asks"], s["deps"].now()) else
                 B._inbox(s["store"], s["asks"], s["listed"], s["st"], s["deps"], _persist(s)))


def push(s: TickState) -> dict:
    return _step(s, "push", lambda: B._push_unpushed(s["asks"], s["deps"]))


def problems(s: TickState) -> dict:       # system problem cards that failed to send last time
    return _step(s, "problems", lambda: B.flush_problems(s["st"], s["deps"], _persist(s)))


def save(s: TickState) -> dict:
    B.save_state(s["st"], s["state_path"])
    return {}


def before_relay(s: TickState) -> str:
    return "has_listed" if s.get("listed") else "no_listed"


def before_push(s: TickState) -> str:
    return "has_listed" if s.get("listed") else "no_listed"


@functools.cache
def tick_graph() -> Any:
    return _app(TickState, "begin", (begin, cards, reconcile, rules, relay, sales, inbox, push, problems, save),
                name="idle-buyers", ends=("save",),
                edges=(("begin", "cards"), ("cards", "reconcile"), ("rules", "relay"), ("relay", "sales"),
                       ("inbox", "push"), ("push", "problems"), ("problems", "save")),
                branches={"reconcile": (before_relay, {"has_listed": "rules", "no_listed": "relay"}),
                          "sales": (before_push, {"has_listed": "inbox", "no_listed": "push"})})


def tick(store, deps, *, state_path=None) -> dict:
    return AF.isolated(tick_graph(), {"store": store, "deps": deps, "state_path": state_path})


# ================ relaying the owner's decision (one confirmation request per step) ================

class RelayState(TypedDict, total=False):
    store: Any
    asks: Any
    a: dict
    deps: Any
    held: bool
    it: dict
    rel: dict
    rid: str
    text: str
    sent: tuple
    out: str


def relay_look(s: RelayState) -> dict:
    return {"rel": dict(s["a"].get("relay") or {})}


def relay_gate(s: RelayState) -> str:
    a = s["a"]
    state = s["rel"].get("state")
    if state == "sent":          # last round called Muse without recording the result: ⛔ no resend
        return "crashed"
    if state == "approving":     # no result recorded after tapping the approval sheet last round: ⛔ no re-tap
        return "click_lost"
    if state in ("approval", "allowed"):
        return state
    if a["kind"] == "keepalive_price" and a["status"] == "declined":   # a price cut Gideon itself proposed was refused: no buyer to turn down, don't bother Muse
        return "skip"
    return "todo"


def crashed(s: RelayState) -> dict:
    return {"out": B._relay_crashed(s["store"], s["asks"], s["a"], s["deps"])}


def click_lost(s: RelayState) -> dict:
    return {"out": B._to_owner(s["store"], s["asks"], s["a"], s["deps"],
                               "上一轮点审批单之后没记下结果(进程中断),⛔ 不会再点;请看一眼审批单还在不在",
                               state="unknown", last_error="点审批单之后没记下结果(进程中断)")}


def sheet(s: RelayState) -> dict:
    return {"out": B._approval(s["store"], s["asks"], s["a"], s["deps"])}


def followup(s: RelayState) -> dict:
    return {"out": B._after_allow(s["store"], s["asks"], s["a"], s["deps"])}


def skip(s: RelayState) -> dict:
    s["asks"].update(s["a"], relay={**(s["a"].get("relay") or {}), "state": "skipped"})
    return {"out": "skipped"}


def hold_check(s: RelayState) -> dict:
    """A price-change approval sheet is still open (waiting to be checked / tapped, waiting for Muse) / a platform question's approval sheet is still on screen: ⛔ don't send Muse another relay (a newly popped sheet would
    cover it, be judged as something else → handed to the owner for nothing); relay next round."""
    deps = s["deps"]
    return {"held": B.price_sheet_open(s["asks"], deps.now()) or A.card_open(s["store"].list("listed"), deps, deps.now())}


def after_hold(s: RelayState) -> str:
    return "held" if s.get("held") else "send"


def held(s: RelayState) -> dict:
    return {"out": "held"}


def claim_relay(s: RelayState) -> dict:
    """⛔ Record state=sent before calling Muse: if it dies in between, the next round sees sent, treats the result as unknown and doesn't resend."""
    asks, a, rel = s["asks"], s["a"], s["rel"]
    it = s["store"].get(a["item_id"])
    rid = f"idle-ask-{a['id']}-{a['status']}-{a['rev']}-{int(rel.get('tries', 0))}"
    current_meetup = a["kind"] != "meetup" or asks.latest_meetup(it["id"]) == a["id"]
    text = B.relay_prompt(it, a, current_meetup=current_meetup)
    a = asks.update(a, relay={**rel, "state": "sent", "rid": rid})
    return {"it": it, "a": a, "rid": rid, "text": text}


def call_muse(s: RelayState) -> dict:
    sent = s["deps"].chat(s["text"], s["rid"])
    return {"sent": sent, "rel": {**s["rel"], "rid": s["rid"], "text": s["text"]}}


def after_muse(s: RelayState) -> str:
    status, res, _ = s["sent"]
    if status == "failed":
        return "retry" if int(s["rel"].get("tries", 0)) + 1 < B.RELAY_TRIES else "give_up"
    if status != "succeeded":
        return "unknown"
    reply, rs = str(res.get("reply", "")), str(res.get("reply_status", ""))
    a = s["a"]
    if rs == "approval" and B.approvable(a):   # Muse waiting for approval to change the price ≠ not received: check then tap, ⛔ don't treat as failure
        return "approval"
    if not (a["kind"] == "mark_sold" and a["status"] == "approved") and not (rs == "done" and B.acked(reply)):
        return "refused"
    return "done"


def _replied(s: RelayState, state: str) -> dict:
    res = s["sent"][1]
    return {**s["rel"], "state": state, "reply": str(res.get("reply", ""))[:2000],
            "reply_status": str(res.get("reply_status", ""))}


def retry(s: RelayState) -> dict:
    tries = int(s["rel"].get("tries", 0)) + 1
    s["asks"].update(s["a"], relay={**s["rel"], "state": "todo", "tries": tries, "last_error": s["sent"][2][:200]})
    return {"out": "retry"}


def give_up(s: RelayState) -> dict:
    tries, msg = int(s["rel"].get("tries", 0)) + 1, s["sent"][2]
    a = s["asks"].update(s["a"], relay={**s["rel"], "state": "failed", "tries": tries, "last_error": msg[:200]})
    B._notify_relay_failed(s["store"], s["it"], a, s["deps"], f"连续 {tries} 次没发出去:{msg[:120]}")
    return {"out": "failed"}


def lost(s: RelayState) -> dict:
    status, _, msg = s["sent"]
    a = s["asks"].update(s["a"], relay={**s["rel"], "state": "unknown", "last_error": f"{status}:{msg[:160]}"})
    B._notify_relay_failed(s["store"], s["it"], a, s["deps"], f"发给 Muse 的消息结果不明({status})")
    return {"out": "unknown"}


def to_sheet(s: RelayState) -> dict:
    a = s["asks"].update(s["a"], relay=_replied(s, "approval"))
    return {"a": a, "out": B._approval(s["store"], s["asks"], a, s["deps"])}


def refused(s: RelayState) -> dict:
    """Muse didn't answer OK (refused / waiting for permission / unfinished): it may not comply, tell the owner to say it themselves (seen: Muse says only the owner can decide)."""
    rel = _replied(s, "refused")
    a = s["asks"].update(s["a"], relay=rel)
    reply = str(s["sent"][1].get("reply", ""))
    B._notify_relay_failed(s["store"], s["it"], a, s["deps"],
                           f"Muse 没回 OK,原话:{reply[:300] or '(空)'}({rel['reply_status']})")
    return {"out": "refused"}


def done(s: RelayState) -> dict:
    s["asks"].update(s["a"], relay=_replied(s, "done"))
    return {"out": "done"}


@functools.cache
def relay_graph() -> Any:
    ends = ("crashed", "click_lost", "sheet", "followup", "skip", "held", "retry", "give_up", "lost", "to_sheet", "refused",
            "done")
    return _app(RelayState, "relay_look",
                (relay_look, crashed, click_lost, sheet, followup, skip, hold_check, held, claim_relay, call_muse, retry,
                 give_up, lost, to_sheet, refused, done),
                name="idle-relay", ends=ends, edges=(("claim_relay", "call_muse"),),
                branches={"relay_look": (relay_gate, {"crashed": "crashed", "click_lost": "click_lost", "approval": "sheet",
                                                      "allowed": "followup", "skip": "skip", "todo": "hold_check"}),
                          "hold_check": (after_hold, {"held": "held", "send": "claim_relay"}),
                          "call_muse": (after_muse, {"retry": "retry", "give_up": "give_up", "unknown": "lost",
                                                     "approval": "to_sheet", "refused": "refused", "done": "done"})})


def relay_one(store, asks, a: dict, deps) -> str:
    return AF.isolated(relay_graph(), {"store": store, "asks": asks, "a": a, "deps": deps})


# ================ after the approval sheet is allowed: look at Muse's reply ================

class FollowState(TypedDict, total=False):
    store: Any
    asks: Any
    a: dict
    deps: Any
    it: dict
    rel: dict
    got: dict
    skip: str
    out: str


def follow_look(s: FollowState) -> dict:
    return {"rel": dict(s["a"].get("relay") or {}), "it": s["store"].get(s["a"]["item_id"])}


def follow_peek(s: FollowState) -> dict:
    """Read-only look at Muse's reply after the relay message."""
    rel = s["rel"]
    polls = int(rel.get("polls", 0))
    try:
        got = s["deps"].peek(rel["text"], f"{rel['rid']}-pk{polls}")
    except Exception as e:      # the phone couldn't be used (check-in window / busy): look again next round
        return {"got": {}, "skip": f"peek_skip:{type(e).__name__}"}
    return {"got": got, "rel": {**rel, "polls": polls + 1}, "skip": f"waiting:{got.get('status')}"}


def _last_line(got: dict) -> str:
    return next((t for t in reversed(str(got.get("reply", "")).splitlines()) if t.strip()), "")


def after_follow(s: FollowState) -> str:
    """Judge only the last paragraph (before it are Muse's "approval needed" sentences from before approving). Another approval sheet popped after the relay message (found) → check again;
    can't find the sheet for our own message (covering the chat, maybe from keep-alive / publishing) ⛔ treat as this one, just tell the owner once; never read within AFTER_ALLOW_WAIT →
    a price-cut suggestion relies on keep-alive reading back the current price, others are result unknown (past this limit close by timeout even if covered by a sheet / cards keep failing to send, ⛔ leaving the request hanging forever)."""
    got, rel, a = s["got"], s["rel"], s["a"]
    if got.get("status") == "approval" and got.get("found"):
        # said gone when going to tap, now visible again: unsure, ⛔ don't keep waking the phone
        return "seen_again" if (rel.get("approve") or {}).get("decision") == "none" else "reapprove"
    waiting = s["deps"].now() - B._iso(rel["allowed_at"]) <= B.AFTER_ALLOW_WAIT
    if got.get("status") == "approval" and not rel.get("covered") and waiting:
        return "covered"      # sheet covers the chat, our own message not found: tell the owner once (⛔ tap)
    if got.get("found") and got.get("status") == "done" and not got.get("truncated"):
        last = _last_line(got)
        cannot = P.said_cannot(last)
        return "ok" if B.acked(last) or (not cannot and a["kind"] == "keepalive_price") else "no"
    if waiting:
        return "wait"
    return "price_timeout" if a["kind"] == "keepalive_price" else "timeout"


def _how(rel: dict) -> str:
    return ("Gideon 核对审批单后点了允许" if (rel.get("approve") or {}).get("decision") == "allow"
            else "Gideon 去点审批单时它已不在(可能你在手机上点过了)")


def seen_again(s: FollowState) -> dict:
    a = s["asks"].update(s["a"], relay=s["rel"])
    return {"out": B._to_owner(s["store"], s["asks"], a, s["deps"],
                               "Gideon 去点时没看到审批单,之后又看见了,认不准,这次没替你点")}


def reapprove(s: FollowState) -> dict:
    a = s["asks"].update(s["a"], relay={**s["rel"], "state": "approval"})
    return {"out": B._approval(s["store"], s["asks"], a, s["deps"])}


def covered(s: FollowState) -> dict:
    a = s["asks"].update(s["a"], relay=s["rel"])
    return {"out": B._covered(s["store"], s["asks"], a, s["deps"])}


def _read_reply(s: FollowState) -> dict:
    return {**s["rel"], "reply": str(s["got"].get("reply", ""))[:2000], "reply_status": "done"}


def reply_ok(s: FollowState) -> dict:
    rel = _read_reply(s)
    if (rel.get("approve") or {}).get("decision") != "allow":
        rel["note"] = "去点审批单时它已不在,Gideon 没点,没确认是允许;改没改成看读回"
    s["asks"].update(s["a"], relay={**rel, "state": "done"})
    return {"out": "done"}


def reply_no(s: FollowState) -> dict:
    rel = _read_reply(s)
    a = s["asks"].update(s["a"], relay={**rel, "state": "refused"})
    B._notify_relay_failed(s["store"], s["it"], a, s["deps"], f"{_how(rel)},Muse 之后回:{_last_line(s['got'])[:300] or '(空)'}")
    return {"out": "refused"}


def keep_waiting(s: FollowState) -> dict:
    s["asks"].update(s["a"], relay=s["rel"])
    return {"out": s["skip"]}


def price_timeout(s: FollowState) -> dict:      # no reply read: whether the price changed is left to keep-alive reading the current price (red card if unreadable for 48h)
    s["asks"].update(s["a"], relay={**s["rel"], "state": "done", "note": "审批之后没读到 Muse 的回复,等查状态读回现价"})
    return {"out": "done_unread"}


def timeout(s: FollowState) -> dict:
    a = s["asks"].update(s["a"], relay={**s["rel"], "state": "unknown", "last_error": "审批之后没读到 Muse 的回复"})
    hours = int(B.AFTER_ALLOW_WAIT.total_seconds() // 3600)
    B._notify_relay_failed(s["store"], s["it"], a, s["deps"], f"{_how(s['rel'])},但 {hours} 小时内没读到 Muse 的回复")
    return {"out": "unknown"}


@functools.cache
def follow_graph() -> Any:
    ends = ("seen_again", "reapprove", "covered", "reply_ok", "reply_no", "keep_waiting", "price_timeout", "timeout")
    return _app(FollowState, "follow_look",
                (follow_look, follow_peek, seen_again, reapprove, covered, reply_ok, reply_no, keep_waiting, price_timeout, timeout),
                name="idle-relay-followup", ends=ends, edges=(("follow_look", "follow_peek"),),
                branches={"follow_peek": (after_follow, {"seen_again": "seen_again", "reapprove": "reapprove",
                                                         "covered": "covered",
                                                         "ok": "reply_ok", "no": "reply_no", "wait": "keep_waiting",
                                                         "price_timeout": "price_timeout", "timeout": "timeout"})})


def follow(store, asks, a: dict, deps) -> str:
    return AF.isolated(follow_graph(), {"store": store, "asks": asks, "a": a, "deps": deps})


# ================ reading the conversation (only when due) ================

class InboxState(TypedDict, total=False):
    store: Any
    asks: Any
    listed: list
    st: dict
    deps: Any
    persist: Any
    now: datetime
    got: dict
    peek_error: str
    prid: str
    ref: str
    held: bool
    batch: list
    asked: list
    text: str
    rid: str
    sent: tuple
    out: str


def seed(s: InboxState) -> dict:
    now = s["deps"].now()
    B._seed_since(s["st"], s["listed"], now)
    return {"now": now}


def inbox_gate(s: InboxState) -> str:
    """Previous message unfinished → look back at it first (⛔ no new question); otherwise decide by clock / cadence whether to read this round."""
    now, st = s["now"], s["st"]
    pend = st.get("pending")
    if pend:
        return "gave_up" if now - B._iso(pend["at"]) > B.INBOX_WAIT else "peek"
    local = now.astimezone(B.HOME_TZ)
    if not B.INBOX_HOURS[0] <= local.hour < B.INBOX_HOURS[1]:
        return "quiet"
    last = st.get("last_try") or st.get("last_ok")
    if last and now - B._iso(last) < B.INBOX_GAP:
        return "not_due"
    return "ask"


def gave_up(s: InboxState) -> dict:
    s["st"].pop("pending", None)
    return {"out": "inbox_gave_up"}


def quiet(s: InboxState) -> dict:
    return {"out": "inbox_quiet_hours"}


def not_due(s: InboxState) -> dict:
    return {"out": "inbox_not_due"}


def peek(s: InboxState) -> dict:
    pend = s["st"]["pending"]
    prid = f"{pend['rid']}-pk{int(pend.get('polls', 0))}"
    try:
        got = s["deps"].peek(pend["sent"], prid)
    except Exception as e:          # the phone couldn't be used (check-in window / busy): look again next round
        return {"peek_error": type(e).__name__}
    pend["polls"] = int(pend.get("polls", 0)) + 1
    return {"got": got, "prid": prid}


def after_peek(s: InboxState) -> str:
    if s.get("peek_error"):
        return "skip"
    got = s["got"]
    if got.get("found") and got.get("status") == "done" and not got.get("truncated"):
        return "reply"
    if got.get("status") == "approval" and not s["st"]["pending"].get("told"):
        return "approval"
    return "waiting"


def peek_skip(s: InboxState) -> dict:
    return {"out": f"inbox_peek_skip:{s['peek_error']}"}


def archive(s: InboxState) -> dict:
    """peek doesn't go through the executor, for when the original rid's Muse reply was unfinished; a fully read one is archived under the peek's request id and the card quotes it."""
    return {"ref": B._archive_peek(s["deps"], s["prid"], str(s["got"].get("reply", "")), s["st"]["pending"]["rid"])}


def after_archive(s: InboxState) -> str:
    """Not archived: don't handle it this time (the original is only on the phone), peek and archive again next round."""
    return "archive_failed" if not s.get("ref") and getattr(s["deps"], "archive", None) else "process"


def archive_failed(s: InboxState) -> dict:
    return {"out": "inbox_archive_failed"}


def process_peeked(s: InboxState) -> dict:
    pend = s["st"]["pending"]
    return {"out": B._on_inbox(s["asks"], s["listed"], str(s["got"].get("reply", "")), pend["rid"], s["st"], s["deps"],
                               pend["at"], ref=s["ref"], persist=s.get("persist"), asked=pend.get("items"))}


def peek_approval(s: InboxState) -> dict:
    pend = s["st"]["pending"]
    pend["told"] = True
    B._tell_allow(s["deps"], pend["rid"])
    return {"out": "inbox_waiting"}


def peek_waiting(s: InboxState) -> dict:
    return {"out": "inbox_waiting"}


def hold_inbox(s: InboxState) -> dict:
    return {"held": A.card_open(s["listed"], s["deps"], s["now"])}


def after_inbox_hold(s: InboxState) -> str:
    return "held" if s.get("held") else "ask"


def inbox_held(s: InboxState) -> dict:
    return {"out": "inbox_held"}


def ask_muse(s: InboxState) -> dict:
    now, st = s["now"], s["st"]
    batch = B.inbox_batch(s["listed"], st, now)
    asked = [it["id"] for it in batch]
    since = min(B._item_since(st, i, now) for i in asked)
    st.setdefault("item_tried", {}).update({i: now.isoformat() for i in asked})
    text = B.inbox_prompt(since, [B._title(it) for it in batch])
    rid = f"idle-inbox-{now.strftime('%Y%m%d%H%M')}"
    st["last_try"] = now.isoformat()
    return {"asked": asked, "text": text, "rid": rid, "sent": s["deps"].chat(text, rid)}


def after_inbox_ask(s: InboxState) -> str:
    status, res, _ = s["sent"]
    if status == "failed":
        return "not_sent"
    rs = str(res.get("reply_status", ""))
    if status == "succeeded" and rs == "done" and not res.get("truncated"):
        return "reply"
    return "approval" if rs == "approval" else "pending"


def not_sent(s: InboxState) -> dict:
    return {"out": f"inbox_failed:{s['sent'][2][:60]}"}


def process_reply(s: InboxState) -> dict:
    return {"out": B._on_inbox(s["asks"], s["listed"], str(s["sent"][1].get("reply", "")), s["rid"], s["st"], s["deps"],
                               s["now"].isoformat(), persist=s.get("persist"), asked=s["asked"])}


def _keep_pending(s: InboxState) -> str:
    """Unfinished / waiting for permission / unknown: reading the chat is read-only, look back in later rounds (⛔ don't resend the same message)."""
    s["st"]["pending"] = {"sent": s["text"], "rid": s["rid"], "at": s["now"].isoformat(), "polls": 0, "items": s["asked"]}
    status, res, _ = s["sent"]
    return f"inbox_pending:{status}/{res.get('reply_status', '')}"


def pending(s: InboxState) -> dict:
    return {"out": _keep_pending(s)}


def pending_approval(s: InboxState) -> dict:
    out = _keep_pending(s)
    s["st"]["pending"]["told"] = True
    B._tell_allow(s["deps"], s["rid"])
    return {"out": out}


@functools.cache
def inbox_graph() -> Any:
    ends = ("gave_up", "quiet", "not_due", "peek_skip", "archive_failed", "process_peeked", "peek_approval", "peek_waiting",
            "inbox_held", "not_sent", "process_reply", "pending", "pending_approval")
    return _app(InboxState, "seed",
                (seed, gave_up, quiet, not_due, peek, peek_skip, archive, archive_failed, process_peeked, peek_approval,
                 peek_waiting, hold_inbox, inbox_held, ask_muse, not_sent, process_reply, pending, pending_approval),
                name="idle-inbox", ends=ends,
                branches={"seed": (inbox_gate, {"gave_up": "gave_up", "peek": "peek", "quiet": "quiet", "not_due": "not_due",
                                                "ask": "hold_inbox"}),
                          "peek": (after_peek, {"skip": "peek_skip", "reply": "archive", "approval": "peek_approval",
                                                "waiting": "peek_waiting"}),
                          "archive": (after_archive, {"archive_failed": "archive_failed", "process": "process_peeked"}),
                          "hold_inbox": (after_inbox_hold, {"held": "inbox_held", "ask": "ask_muse"}),
                          "ask_muse": (after_inbox_ask, {"not_sent": "not_sent", "reply": "process_reply",
                                                         "approval": "pending_approval", "pending": "pending"})})


def read_inbox(store, asks, listed: list[dict], st: dict, deps, persist=None) -> str:
    return AF.isolated(inbox_graph(), {"store": store, "asks": asks, "listed": listed, "st": st, "deps": deps,
                                       "persist": persist})


# ================ standing rules (sent only when the version changes) ================

class RulesState(TypedDict, total=False):
    st: dict
    deps: Any
    is_held: Any
    rules: str
    version: str
    r: dict
    held: bool
    sent: tuple
    out: str


def rules_look(s: RulesState) -> dict:
    st = s["st"]
    text = B.buyer_rules()
    version = B.rules_version(text)
    r = st.get("rules_try") or {}
    if (st.get("rules") != version or r) and r.get("ver") != version:
        generation = int(st.get("rules_generation") or 0) + 1
        st["rules_generation"] = generation
        r = {"ver": version, "n": 0, "generation": generation}
    return {"rules": text, "version": version, "r": r}


def rules_gate(s: RulesState) -> str:
    st, r = s["st"], s["r"]
    if st.get("rules") == s["version"] and not st.get("rules_try"):
        return "current"
    if r.get("at") and s["deps"].now() - B._iso(r["at"]) < B.RULES_RETRY:
        return "cooling"
    return "due"


def rules_idle(s: RulesState) -> dict:
    return {"out": ""}


def rules_hold(s: RulesState) -> dict:          # check for an approval sheet on the phone only when really sending (⛔ waking the phone every round with nothing to send)
    return {"held": bool(s["is_held"]())}


def after_rules_hold(s: RulesState) -> str:
    return "held" if s.get("held") else "send"


def rules_held(s: RulesState) -> dict:
    return {"out": "rules_held"}


def send_rules(s: RulesState) -> dict:
    r = s["r"]
    rid = f"idle-rules-{s['version']}-g{r.get('generation', 0)}" + (f"-{r['n']}" if r["n"] else "")
    return {"sent": s["deps"].chat(s["rules"], rid)}


def after_rules(s: RulesState) -> str:
    status, res, _ = s["sent"]
    if status == "failed":
        return "not_sent"
    ok = status == "succeeded" and res.get("reply_status") == "done" and B.acked(str(res.get("reply", "")))
    return "acked" if ok else "not_acked"


def rules_not_sent(s: RulesState) -> dict:      # not sent: new request_id next round (the same rid would be replayed by the executor as the old failure)
    s["st"]["rules_try"] = {**s["r"], "n": s["r"]["n"] + 1}
    return {"out": f"rules_failed:{s['sent'][2][:60]}"}


def _note_reply(s: RulesState) -> str:
    status, res, _ = s["sent"]
    reply = str(res.get("reply", ""))
    s["st"]["rules_reply"] = {"status": status, "reply_status": res.get("reply_status"), "reply": reply[:300]}
    return reply


def rules_acked(s: RulesState) -> dict:
    _note_reply(s)
    s["st"]["rules"] = s["version"]
    s["st"].pop("rules_try", None)
    return {"out": "rules:ok"}


def rules_not_acked(s: RulesState) -> dict:
    """Refused / unfinished / unknown: ⛔ no resend this round; tell the owner once, resend with a new id after 24 hours."""
    reply = _note_reply(s)
    st, r, version, deps = s["st"], s["r"], s["version"], s["deps"]
    status, res, _ = s["sent"]
    st["rules_try"] = {**r, "n": r["n"] + 1, "at": deps.now().isoformat()}
    if status == "succeeded" and r.get("told") != version:
        try:
            if deps.send_card(B.rules_refused_card(reply), f"idle-rules-refused:{version}"):
                st["rules_try"]["told"] = version
        except Exception as e:
            print(f"⛔ reminder that the rules were refused not sent: {type(e).__name__}: {e}")
    return {"out": f"rules_not_acked:{status}/{res.get('reply_status')}"}


@functools.cache
def rules_graph() -> Any:
    ends = ("rules_idle", "rules_held", "rules_not_sent", "rules_acked", "rules_not_acked")
    return _app(RulesState, "rules_look",
                (rules_look, rules_idle, rules_hold, rules_held, send_rules, rules_not_sent, rules_acked, rules_not_acked),
                name="idle-rules", ends=ends,
                branches={"rules_look": (rules_gate, {"current": "rules_idle", "cooling": "rules_idle", "due": "rules_hold"}),
                          "rules_hold": (after_rules_hold, {"held": "rules_held", "send": "send_rules"}),
                          "send_rules": (after_rules, {"not_sent": "rules_not_sent", "acked": "rules_acked",
                                                       "not_acked": "rules_not_acked"})})


def standing_rules(st: dict, deps, held) -> str:
    return AF.isolated(rules_graph(), {"st": st, "deps": deps, "is_held": held})
