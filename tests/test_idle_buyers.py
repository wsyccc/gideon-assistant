# -*- coding: utf-8 -*-
"""Buyer conversations and sales: confirmation requests (floor declined by code), owner buttons, relaying to Muse, mark-sold -> sale record + sale card, standing rules,
periodic conversation reading pushing only new ones. The DB is the throwaway PG from tests/pgtmp.py; Muse (chat / peek) and card sending are fake; never touches the phone or Feishu.
Card / toast fragments and item names are Chinese by design (owner-facing text); Muse replies are English."""
from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from gideon.connectors import museapprove as A
from gideon.connectors import musechat as MC
from gideon.dev import backlogdb as BD
from gideon.core.executor import BeforeEffectError
from gideon.idle import buyers as B
from gideon.idle import draft as D
from gideon.idle import keepalive as K
from gideon.idle import publish as P
from gideon.idle.store import IdleError, Store

NOW = datetime(2026, 11, 11, 20, 0, tzinfo=timezone.utc)      # local 12:00
TITLE = "Sony WH-1000XM4 headphones"


@pytest.fixture
def store(pgdb):
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    return Store(c.pg("gideon_rw", name))


def listed(store, floor=150):
    it = store.add(name="Sony headphones", floor_cad=floor)
    store.transition(it["id"], "researched", research={})
    d = {"title": TITLE, "price_cad": 170, "floor_cad": floor, "publish": {"final": {"title": TITLE, "price_cad": 170}}}
    store.transition(it["id"], "drafted", draft=d)
    store.transition(it["id"], "approved", expect="drafted")
    return store.transition(it["id"], "listed")


class Muse:
    """chat returns (status, reply, reply_status) from replies in order; peeks returns peek results in order."""

    def __init__(self, replies=(), peeks=()):
        self.replies, self.peeks = list(replies), list(peeks)
        self.said, self.peeked = [], []

    def chat(self, text, rid):
        self.said.append((rid, text))
        st, reply, rs = self.replies.pop(0) if self.replies else ("succeeded", "OK", "done")
        return st, ({"reply": reply, "reply_status": rs} if st == "succeeded" else {}), "msg"

    def peek(self, sent, rid):
        self.peeked.append(sent)
        return self.peeks.pop(0)


class Clock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t


def deps(muse, cards=None, now=None, send=None):
    cards = [] if cards is None else cards

    def send_card(card, key):
        if send:
            return send(card, key)
        cards.append((key, card))
        return f"om_{len(cards)}"
    return P.Deps(chat=muse.chat, peek=muse.peek, send_card=send_card, now=now or Clock(),
                  push_photos=lambda it: pytest.fail("buyer stage never pushes photos"))


def click(store, a, act, owner=True):
    a = B.Asks.of(store).get(a["id"])
    it = store.get(a["item_id"])
    button = next((b["value"] for el in B.ask_card(it, a)["elements"] for b in el.get("actions", [])
                   if b["value"]["act"] == act), {"ask": a["id"], "st": a["status"], "act": act})
    return B.handle_action(store, button, is_owner=owner, now=lambda: NOW)


def tick(store, d, tmp_path):
    return B.tick(store, d, state_path=tmp_path / "st.json")


# ---------- confirmation requests: floor decided by code ----------

def test_below_floor_offer_is_declined_by_code_and_floor_never_reaches_muse(store, tmp_path):
    # Fails if: the below check is removed -> below-floor counter-offers just stay pending; or relay_prompt contains the floor number
    it = listed(store)
    a, new = B.ask(store, it, kind="concession", summary="Buyer Sam offers 120", buyer="Sam", amount=120)
    assert new and a["status"] == "declined" and a["decided_by"] == "floor"
    ok, _ = B.ask(store, it, kind="concession", summary="Buyer Kim offers 160", buyer="Kim", amount=160)
    assert ok["status"] == "pending"
    muse = Muse()
    tick(store, deps(muse), tmp_path)
    relays = [t for rid, t in muse.said if rid.startswith("idle-ask-")]
    assert len(relays) == 1 and "DECLINED" in relays[0] and "150" not in relays[0] and "never reveal" in relays[0]


def test_ask_replay_returns_same_row_and_validates(store):
    # Fails if: the key lacks content / includes randomness -> replays create two requests, or distinct matters are swallowed
    it = listed(store)
    a1, n1 = B.ask(store, it, kind="meetup", summary="Saturday 2pm at Northgate mall", buyer="Sam")
    a2, n2 = B.ask(store, it, kind="meetup", summary="Saturday 2pm at Northgate mall", buyer="Sam")
    a3, _ = B.ask(store, it, kind="meetup", summary="Sunday 3pm at Northgate mall", buyer="Sam")
    assert n1 and not n2 and a1["id"] == a2["id"] != a3["id"]
    with pytest.raises(IdleError):                 # counter-offer without amount
        B.ask(store, it, kind="concession", summary="x")
    with pytest.raises(IdleError):
        B.ask(store, it, kind="bogus", summary="x")
    fresh = store.add(name="没上架的")
    with pytest.raises(IdleError):                 # unlisted items can't be marked sold
        B.ask(store, fresh, kind="mark_sold", summary="x", amount=10)


# ---------- owner taps buttons ----------

def test_only_alex_and_current_rev_can_decide(store):
    # Fails if: is_owner / rev checks are removed -> others or stale cards can decide for the owner
    it = listed(store)
    a, _ = B.ask(store, it, kind="meetup", summary="Saturday 2pm", buyer="Sam")
    resp, c = click(store, a, "ask_yes", owner=False)
    assert c is None and "无权限" in str(resp)
    stale = B.handle_action(store, {"idle": it["id"], "act": "ask_yes", "ask": a["id"], "st": "declined"},
                            is_owner=True)
    assert stale[1] is None and B.Asks.of(store).get(a["id"])["status"] == "pending"
    resp, c = click(store, a, "ask_yes")
    row = B.Asks.of(store).get(a["id"])
    assert row["status"] == "approved" and row["decided_by"] == "alex" and row["relay"]["state"] == "todo"
    assert "已同意" in str(c)
    old = {"idle": it["id"], "act": "ask_no", "ask": a["id"], "st": "pending"}      # tapping an old card again: nothing written
    assert B.handle_action(store, old, is_owner=True)[1] is None
    assert B.Asks.of(store).get(a["id"])["status"] == "approved"


def test_alex_can_override_floor_decline(store):
    # Fails if: code-declined requests can't be changed by the owner (no way to accept); or ask_no can change a code-declined request
    it = listed(store)
    a, _ = B.ask(store, it, kind="concession", summary="offers 100", amount=100)
    assert "仍然同意" in str(B.ask_card(it, a)) and "ask_no" not in str(B.ask_card(it, a))
    assert click(store, a, "ask_no")[1] is None
    click(store, a, "ask_yes")
    row = B.Asks.of(store).get(a["id"])
    assert row["status"] == "approved" and row["decided_by"] == "alex"


def test_card_buttons_route_through_draft_handler(store):
    # Fails if: draft.handle_action doesn't route ask_* -> buttons hit draft-approval logic and report "unknown action"
    it = listed(store)
    a, _ = B.ask(store, it, kind="meetup", summary="Saturday 2pm")
    resp, c = D.handle_action(store, {"idle": it["id"], "act": "ask_no", "ask": a["id"], "st": a["status"]}, is_owner=True)
    assert c is not None and B.Asks.of(store).get(a["id"])["status"] == "declined"


# ---------- relaying to Muse ----------

def test_relay_failed_retries_new_rid_then_tells_alex(store, tmp_path):
    # Fails if: failed doesn't get a new request_id (executor replays the old failure) / infinite retries / owner not told at the limit
    it = listed(store)
    a, _ = B.ask(store, it, kind="meetup", summary="Saturday 2pm")
    click(store, a, "ask_yes")
    muse, cards = Muse(replies=[("failed", "", "")] * 4), []
    B.save_state({"rules": B.rules_version(B.buyer_rules())}, tmp_path / "s.json")           # rules already sent, no reading at night: only relaying is left
    d = deps(muse, cards, now=Clock(datetime(2026, 11, 11, 7, 0, tzinfo=timezone.utc)))
    for _ in range(4):
        B.tick(store, d, state_path=tmp_path / "s.json")
    rids = [rid for rid, _ in muse.said if rid.startswith("idle-ask-")]
    assert len(rids) == 4 and len(set(rids)) == 4
    row = B.Asks.of(store).get(a["id"])
    assert row["relay"]["state"] == "failed" and any("没确认收到你的决定" in str(c) for _, c in cards)
    B.tick(store, d, state_path=tmp_path / "s.json")
    assert len([r for r, _ in muse.said if r.startswith("idle-ask-")]) == 4


def test_relay_unknown_or_crash_never_resends(store, tmp_path):
    # Fails if: unknown / a crash after sent last round causes a resend -> Muse receives the decision twice
    it = listed(store)
    a, _ = B.ask(store, it, kind="meetup", summary="Saturday 2pm")
    click(store, a, "ask_yes")
    muse, cards = Muse(replies=[("unknown", "", "")]), []
    B.save_state({"rules": B.rules_version(B.buyer_rules())}, tmp_path / "st.json")
    night = Clock(datetime(2026, 11, 11, 7, 0, tzinfo=timezone.utc))
    tick(store, deps(muse, cards, now=night), tmp_path)
    tick(store, deps(muse, cards, now=night), tmp_path)
    assert len([r for r, _ in muse.said if r.startswith("idle-ask-")]) == 1
    assert B.Asks.of(store).get(a["id"])["relay"]["state"] == "unknown" and any("没确认收到你的决定" in str(c) for _, c in cards)
    b, _ = B.ask(store, it, kind="meetup", summary="Sunday 3pm")
    click(store, b, "ask_no")
    row = B.Asks.of(store).get(b["id"])
    B.Asks.of(store).update(row, relay={**row["relay"], "state": "sent"})      # simulate: process interrupted after persisting sent
    muse2 = Muse()
    tick(store, deps(muse2, []), tmp_path)
    assert not [r for r, _ in muse2.said if r.startswith("idle-ask-")]
    assert B.Asks.of(store).get(b["id"])["relay"]["state"] == "unknown"


def test_relay_drops_summary_that_fails_privacy_gate(store):
    # Fails if: the summary goes into muse.chat verbatim -> a summary with a street address makes the privacy gate reject the whole message and the decision is never relayed
    it = listed(store)
    a, _ = B.ask(store, it, kind="meetup", summary="Pickup at 1234 Main Street tonight", buyer="Sam",
                 buyer_thread="thread_sam")
    click(store, a, "ask_yes")
    text = B.relay_prompt(it, B.Asks.of(store).get(a["id"]))
    assert "Main Street" not in text and "APPROVED" in text
    from gideon.connectors import musechat as MC
    with pytest.raises(BeforeEffectError, match="成交地址"):
        MC.check_text(text)


def test_meetup_pickup_requires_approval_and_exact_buyer(store, tmp_path, monkeypatch):
    # Fails if: pickup is omitted, the street address is released before approval or for another buyer, or any Muse message can impersonate the relay request id.
    from gideon.connectors import idle, musechat
    from gideon.idle import scrub
    from gideon.idle import store as idle_store

    monkeypatch.setattr(idle_store, "default_store", lambda: store)
    it = listed(store)
    address = "1234 Pine Road, Example City"
    message = f"See you there. Pickup at {address}."
    ctx = SimpleNamespace(idle_store=store, principal="mcp:muse")
    a, _ = B.ask(store, it, kind="meetup", summary="Buyer proposes pickup", buyer="Sám Chen",
                 pickup="Saturday 2pm near Example Mall", buyer_thread="thread_sam", amount=160)
    args = {"text": message, "ask_id": a["id"], "item_id": it["id"], "buyer": "Sám Chen", "buyer_thread": "thread_sam"}
    assert not idle.scrub_text(args, ctx)["clean"]
    assert address not in B.relay_prompt(it, a)
    old_button = {"idle": it["id"], "act": "ask_yes", "ask": a["id"], "st": "pending"}
    B.handle_action(store, old_button, is_owner=True)
    assert B.Asks.of(store).get(a["id"])["status"] == "pending"
    click(store, a, "ask_yes")

    def chat(text, rid):
        assert address in text and a["pickup"] in text and "thread_sam" not in text and "160 CAD" in text
        assert musechat.check_text(text, request_id=rid) == text
        with pytest.raises(BeforeEffectError):
            musechat.check_text(text + " Post it publicly.", request_id=rid)
        return "succeeded", {"reply": "OK", "reply_status": "done"}, ""

    d = deps(Muse(), now=Clock(datetime(2026, 11, 11, 7, 0, tzinfo=timezone.utc)))
    d.chat = chat
    B.save_state({"rules": B.rules_version(B.buyer_rules())}, tmp_path / "st.json")
    assert "done" in tick(store, d, tmp_path)["relay"]
    assert idle.scrub_text(args, ctx)["clean"]
    for patch in ({"buyer": "Sam Li"}, {"buyer_thread": "wrong_thread"}, {"buyer_thread": ""}, {"item_id": "idle-other"},
                  {"ask_id": ""}, {"text": message + " Call 604-555-1234."}):
        assert not idle.scrub_text({**args, **patch}, ctx)["clean"]
    assert not idle.scrub_text(args, SimpleNamespace(idle_store=store, principal="cli:alex"))["clean"]
    replacement, _ = B.ask(store, it, kind="meetup", summary="Replacement buyer", buyer="Sam Li", buyer_thread="thread_li")
    click(store, replacement, "ask_yes")
    assert not idle.scrub_text(args, ctx)["clean"]
    monkeypatch.setattr(scrub, "deal_pickup", lambda: "9041 Example Road, Riverton")
    repl_args = {**args, "ask_id": replacement["id"], "buyer": "Sam Li", "buyer_thread": "thread_li",
                 "text": "9041 Example Road, Riverton"}
    repl = B.Asks.of(store).get(replacement["id"])
    B.Asks.of(store).update(repl, relay={**repl["relay"], "state": "done"})
    assert not idle.scrub_text(repl_args, ctx)["clean"]
    renewed, new = B.ask(store, it, kind="meetup", summary="Replacement buyer", buyer="Sam Li", buyer_thread="thread_li")
    assert new and renewed["id"] != replacement["id"] and renewed["status"] == "pending"


# ---------- mark sold: owner approves -> record sale -> Muse marks -> sale card ----------

def test_mark_sold_records_sale_then_marks_and_sends_sale_card_once(store, tmp_path):
    # Fails if: sold without approval / sale info not stored / Muse not asked to mark / sale card sent twice
    it = listed(store)
    a, _ = B.ask(store, it, kind="mark_sold", summary="Sam pays 160", buyer="Sam", amount=160,
                 pickup="Sat 2pm Northgate mall")
    assert store.get(it["id"])["status"] == "listed"
    click(store, a, "ask_yes")
    row = store.get(it["id"])
    sale = row["draft"]["sale"]
    assert row["status"] == "sold" and sale["buyer"] == "Sam" and sale["price_cad"] == 160 and sale["pickup"]
    assert sale["at"] and row["draft"]["sold_cad"] == 160
    muse, cards = Muse(replies=[("succeeded", "Done. SOLD_MARKED: yes", "done")]), []
    tick(store, deps(muse, cards), tmp_path)
    assert any("mark this listing as sold" in t for _, t in muse.said)
    sc = [c for k, c in cards if k.startswith("idle-sale:")]
    assert len(sc) == 1 and "Sam" in str(sc[0]) and "160" in str(sc[0]) and "Muse 回已标" in str(sc[0])
    tick(store, deps(muse, cards), tmp_path)
    assert len([k for k, _ in cards if k.startswith("idle-sale:")]) == 1


def test_mark_sold_cannot_tells_alex_to_mark_himself(store, tmp_path):
    # Fails if: "marked" is reported although Muse says it can't mark
    it = listed(store)
    a, _ = B.ask(store, it, kind="mark_sold", summary="sold", amount=160)
    click(store, a, "ask_yes")
    muse, cards = Muse(replies=[("succeeded", "CANNOT: no access to listing", "done")]), []
    tick(store, deps(muse, cards), tmp_path)
    sc = str([c for k, c in cards if k.startswith("idle-sale:")])
    assert "标不了" in sc and "已标" not in sc.replace("标不了", "")


def test_sale_card_send_failure_retries_next_tick(store, tmp_path):
    # Fails if: an unsent card is recorded as sent -> the owner never gets the sale card
    it = listed(store)
    a, _ = B.ask(store, it, kind="mark_sold", summary="sold", amount=160)
    click(store, a, "ask_yes")
    muse = Muse(replies=[("succeeded", "SOLD_MARKED: yes", "done")])
    tick(store, deps(muse, send=lambda c, k: ""), tmp_path)
    cards = []
    tick(store, deps(muse, cards), tmp_path)
    assert len([k for k, _ in cards if k.startswith("idle-sale:")]) == 1


# ---------- standing rules (Muse settings) ----------

@pytest.mark.parametrize("middle", ["succeeded", "unknown"])
def test_rules_change_then_change_back_gets_a_new_request_id(monkeypatch, middle):
    # Switching back to an old address must really resend to Muse, not reuse an old success receipt.
    from gideon.idle import scrub

    muse = Muse(replies=[("succeeded", "RULES OK", "done"), (middle, "RULES OK", "done"),
                         ("succeeded", "RULES OK", "done")])
    state = {}
    for address in ("Example Mall, Example City", "City Hall, Riverton", "Example Mall, Example City"):
        monkeypatch.setattr(scrub, "public_pickup", lambda: address)
        result = B._rules(state, deps(muse))
        assert result == "rules:ok" or address.startswith("City Hall") and result.startswith("rules_not_acked:unknown")
        assert "Pickup near " + address in muse.said[-1][1]
    assert len({rid for rid, _ in muse.said}) == 3


def test_rules_sent_once_per_version_only_when_listed(store, tmp_path):
    # Fails if: sent every round / sent with nothing listed / not resent after failed
    muse = Muse()
    tick(store, deps(muse), tmp_path)
    assert not muse.said
    listed(store)
    muse = Muse(replies=[("failed", "", ""), ("succeeded", "RULES OK", "done")])
    clock = Clock(datetime(2026, 11, 11, 7, 0, tzinfo=timezone.utc))       # local 23:00: no conversation reading
    tick(store, deps(muse, now=clock), tmp_path)
    tick(store, deps(muse, now=clock), tmp_path)
    tick(store, deps(muse, now=clock), tmp_path)
    rules = [rid for rid, _ in muse.said if rid.startswith("idle-rules-")]
    assert len(rules) == 2 and B.load_state(tmp_path / "st.json")["rules"] == B.rules_version(B.buyer_rules())
    for frag in ("scrub_outbound", "check_floor", "ask_owner", "Pickup near Example Mall, Example City", "never reveal"):
        assert frag in B.buyer_rules()
    from gideon.connectors import musechat as MC
    assert MC.check_text(B.buyer_rules())


# ---------- periodic conversation reading ----------

REPORT = """ITEM: Sony WH-1000XM4 headphones
BUYER: Sam
BUYER_SAID: Is this still available?
MUSE_REPLIED: Yes, it is still available.
ACTION: NONE
---
ITEM: Sony WH-1000XM4 headphones
BUYER: Kim
BUYER_SAID: Would you take 140?
MUSE_REPLIED: Let me check with the owner.
ACTION: OWNER price offer 140"""


def test_inbox_pushes_only_new_and_lists_actions_first(store, tmp_path):
    # Fails if: dedup signatures aren't stored -> the same report is pushed every time; actions not listed separately
    it = listed(store)
    clock = Clock()
    muse, cards = Muse(replies=[("succeeded", "RULES OK", "done"), ("succeeded", REPORT, "done")]), []
    d = deps(muse, cards, now=clock)
    tick(store, d, tmp_path)
    dig = [c for k, c in cards if k.startswith("idle-inbox:")]
    assert len(dig) == 1
    s = str(dig[0])
    assert "要你拍板(1)" in s and s.index("Kim") < s.index("Sam") and "Is this still available?" in s
    rows = B.Asks.of(store).unpushed()
    assert rows == []
    clock.t = NOW + timedelta(minutes=30)          # interval not reached: no new question
    tick(store, d, tmp_path)
    assert len([1 for rid, _ in muse.said if rid.startswith("idle-inbox-")]) == 1
    clock.t = NOW + timedelta(hours=3)             # due again: Muse returns the same two plus a new one
    muse.replies.append(("succeeded", REPORT + "\n---\nITEM: Sony WH-1000XM4 headphones\nBUYER: Lee\n"
                         "BUYER_SAID: Can you ship?\nMUSE_REPLIED: Pickup only.\nACTION: NONE", "done"))
    tick(store, d, tmp_path)
    dig = [c for k, c in cards if k.startswith("idle-inbox:")]
    assert len(dig) == 2 and "Lee" in str(dig[1]) and "Kim" not in str(dig[1])
    sent2 = [t for rid, t in muse.said if rid.startswith("idle-inbox-")][1]
    assert (NOW).strftime("%Y-%m-%d %H:%M") in sent2          # since = time of the last successful read
    conv = store.pg.run("SELECT item_id FROM gideon.idle_convo LIMIT 1;").strip()
    assert conv == it["id"]


def test_inbox_quiet_hours_and_no_listings(store, tmp_path):
    # Fails if: the phone is woken at night to read conversations / unlisted items are asked about
    muse = Muse()
    tick(store, deps(muse), tmp_path)
    assert not muse.said
    listed(store)
    muse = Muse(replies=[("succeeded", "RULES OK", "done")])
    tick(store, deps(muse, now=Clock(datetime(2026, 11, 11, 9, 0, tzinfo=timezone.utc))), tmp_path)   # local 01:00
    assert not [r for r, _ in muse.said if r.startswith("idle-inbox-")]


def test_inbox_push_failure_is_repushed_next_tick(store, tmp_path):
    # Fails if: an unsent card still marks as pushed -> the owner never sees these messages
    listed(store)
    muse = Muse(replies=[("succeeded", "RULES OK", "done"), ("succeeded", REPORT, "done")])
    tick(store, deps(muse, send=lambda c, k: ""), tmp_path)
    assert len(B.Asks.of(store).unpushed()) == 2
    cards = []
    tick(store, deps(muse, cards), tmp_path)
    assert len([1 for k, _ in cards if k.startswith("idle-inbox:")]) == 1 and not B.Asks.of(store).unpushed()


def test_inbox_same_message_turned_owner_is_pushed_again(store, tmp_path):
    # Fails if: the signature lacks action -> a message first reported NONE and later marked OWNER by Muse counts as already pushed, so the decision is never pushed;
    # the signature includes ACTION text -> pushed again whenever Muse rephrases; OWNER -> NONE pushed again
    listed(store)
    one = ("ITEM: Sony WH-1000XM4 headphones\nBUYER: Kim\nBUYER_SAID: Would you take 140?\n"
           "MUSE_REPLIED: Let me check with the owner.\nACTION: ")
    clock = Clock()
    muse, cards = Muse(replies=[("succeeded", "RULES OK", "done"), ("succeeded", one + "NONE", "done")]), []
    d = deps(muse, cards, now=clock)
    tick(store, d, tmp_path)
    dig = lambda: [str(c) for k, c in cards if k.startswith("idle-inbox:")]
    assert len(dig()) == 1 and "要你拍板" not in dig()[0]
    for n, act in enumerate(["OWNER price offer 140", "OWNER buyer offers 140, needs approval", "NONE"], 1):
        clock.t = NOW + timedelta(hours=3 * n)
        muse.replies.append(("succeeded", one + act, "done"))
        tick(store, d, tmp_path)
        assert len(dig()) == 2, (act, dig())          # only the NONE -> OWNER change pushes one more card
    assert "要你拍板(1)" in dig()[1] and "Kim" in dig()[1]
    assert not B.Asks.of(store).unpushed()
    base = {"item": "X", "buyer": "Kim", "said": "140?", "replied": "ok"}
    assert B.convo_sig({**base, "action": ""}) == B._sig("X", "Kim", "140?", "ok")    # NONE rows in the old DB keep their signature, never re-pushed


def test_inbox_approval_waits_then_peeks(store, tmp_path):
    # Fails if: the same message is resent while Muse awaits approval / owner not reminded / not read again after approval
    listed(store)
    muse = Muse(replies=[("succeeded", "RULES OK", "done"), ("succeeded", "", "approval")],
                peeks=[{"found": True, "status": "done", "reply": REPORT, "truncated": False}])
    cards = []
    tick(store, deps(muse, cards), tmp_path)
    assert any(k.startswith("idle-inbox-allow:") for k, _ in cards)
    tick(store, deps(muse, cards, now=Clock(NOW + timedelta(minutes=15))), tmp_path)
    assert len([1 for r, _ in muse.said if r.startswith("idle-inbox-")]) == 1 and len(muse.peeked) == 1
    assert any(k.startswith("idle-inbox:") for k, _ in cards)


def test_inbox_unparsable_reply_is_system_problem_not_buyer(store, tmp_path):
    # Fails if: unrecognized formats are silently dropped; or Muse's raw text goes into idle_convo as a buyer message / produces a "needs your decision" digest card
    listed(store)
    muse = Muse(replies=[("succeeded", "RULES OK", "done"), ("succeeded", "Sam asked about the price, I said 170.", "done")])
    cards = []
    tick(store, deps(muse, cards), tmp_path)
    assert not [k for k, _ in cards if k.startswith("idle-inbox:")]
    pb = [c for k, c in cards if k.startswith("idle-inbox-problem:format:")]
    assert len(pb) == 1 and "I said 170" in str(pb[0]) and "拍板" in str(pb[0]) and "不是买家" in str(pb[0])
    assert store.pg.run("SELECT count(*) FROM gideon.idle_convo;").strip() == "0"
    assert "last_ok" not in B.load_state(tmp_path / "st.json")


MESSENGER_DOWN = ("I can't confirm NO_NEW_MESSAGES - Messenger isn't connected, so I can't check Alex's buyer inbox. "
                  "Connect it here to let me read Marketplace conversations.")


def test_inbox_connector_missing_tells_alex_once_per_day(store, tmp_path):
    # Fails if: "Messenger not connected" is treated as a buyer message / decision card; no "connect Messenger" message; a card every 2 hours; recorded as said although unsent
    listed(store)
    clock = Clock()
    muse = Muse(replies=[("succeeded", "RULES OK", "done"), ("succeeded", MESSENGER_DOWN, "done")])
    tick(store, deps(muse, send=lambda c, k: "", now=clock), tmp_path)          # card not sent
    cards = []
    clock.t = NOW + timedelta(hours=3)
    muse.replies.append(("succeeded", MESSENGER_DOWN, "done"))
    tick(store, deps(muse, cards, now=clock), tmp_path)
    pb = [c for k, c in cards if k.startswith("idle-inbox-problem:connector:")]
    assert len(pb) == 1 and "要你接 Messenger" in str(pb[0]) and "这不是买家发来的消息" in str(pb[0])
    assert not [k for k, _ in cards if k.startswith("idle-inbox:")]
    assert store.pg.run("SELECT count(*) FROM gideon.idle_convo;").strip() == "0"
    clock.t = NOW + timedelta(hours=6)                                          # same class not repeated within 24 hours
    muse.replies.append(("succeeded", MESSENGER_DOWN.replace("here", "now"), "done"))
    tick(store, deps(muse, cards, now=clock), tmp_path)
    assert len([1 for k, _ in cards if k.startswith("idle-inbox-problem:")]) == 1
    assert len([1 for r, _ in muse.said if r.startswith("idle-inbox-")]) == 3
    clock.t = NOW + timedelta(hours=8)                                          # cleared once healthy; report immediately if it breaks again
    muse.replies.append(("succeeded", "NO_NEW_MESSAGES", "done"))
    tick(store, deps(muse, cards, now=clock), tmp_path)
    assert not B.load_state(tmp_path / "st.json")["inbox_problem"].get("told")


def test_inbox_partial_report_pushes_parsed_and_problem_separately(store, tmp_path):
    # Fails if: with partial recognition the raw text is mixed into the buyer digest / treated as a connector problem (recognized buyer blocks = connection works)
    listed(store)
    muse = Muse(replies=[("succeeded", "RULES OK", "done"),
                         ("succeeded", REPORT + "\n---\nITEM: Lamp\nBUYER: Joe, Messenger thread unreadable", "done")])
    cards = []
    tick(store, deps(muse, cards), tmp_path)
    dig = [c for k, c in cards if k.startswith("idle-inbox:")]
    assert len(dig) == 1 and "Kim" in str(dig[0]) and "unreadable" not in str(dig[0])
    assert [k for k, _ in cards if k.startswith("idle-inbox-problem:format:")]
    assert B.inbox_problem(MESSENGER_DOWN, False) == "connector" and B.inbox_problem(MESSENGER_DOWN, True) == "format"
    assert B.inbox_problem("Sam asked, I said 170.", False) == "format"
    # Fails if: the criterion falls back to "mentions messenger / connector = not connected" -> a buyer mentioning Messenger makes the owner go connect it
    assert B.inbox_problem("Sam asked if he can reach you on Messenger instead, I said yes.", False) == "format"
    assert B.inbox_problem("I can't check buyer conversations without tools.", False) == "connector"


def test_inbox_format_problems_each_distinct_reply_told_and_retried(store, tmp_path):
    # Fails if: format is also throttled for 24 hours -> a second, different raw text (possibly with buyer messages) is swallowed; the same raw text is pushed repeatedly;
    #     an unsent card loses the raw text (must be resent even when the next round doesn't read conversations)
    listed(store)
    clock = Clock()
    muse = Muse(replies=[("succeeded", "RULES OK", "done"), ("succeeded", "Sam wants 150, said ok?", "done")])
    tick(store, deps(muse, send=lambda c, k: "", now=clock), tmp_path)          # not sent
    cards = []
    clock.t = NOW + timedelta(minutes=15)                                       # reading interval not reached: resend only
    tick(store, deps(muse, cards, now=clock), tmp_path)
    pb = [c for k, c in cards if k.startswith("idle-inbox-problem:format:")]
    assert len(pb) == 1 and "Sam wants 150" in str(pb[0]) and "idle-inbox-" in str(pb[0])   # carries the request id so the full text can be looked up
    assert len([1 for r, _ in muse.said if r.startswith("idle-inbox-")]) == 1
    clock.t = NOW + timedelta(hours=3)
    muse.replies.append(("succeeded", "Sam wants 150, said ok?", "done"))      # identical: not pushed again
    tick(store, deps(muse, cards, now=clock), tmp_path)
    clock.t = NOW + timedelta(hours=6)
    muse.replies.append(("succeeded", "Lee asked: pickup tonight at 7?", "done"))   # a different one: push
    tick(store, deps(muse, cards, now=clock), tmp_path)
    pb = [c for k, c in cards if k.startswith("idle-inbox-problem:format:")]
    assert len(pb) == 2 and "pickup tonight" in str(pb[1])


def test_inbox_connector_throttle_is_per_kind(store, tmp_path):
    # Fails if: throttling remembers only the latest class -> alternating connector, format, connector pushes a second connector within 24 hours
    listed(store)
    clock = Clock(datetime(2026, 11, 11, 16, 0, tzinfo=timezone.utc))
    muse = Muse(replies=[("succeeded", "RULES OK", "done"), ("succeeded", MESSENGER_DOWN, "done")])
    cards = []
    for h, rep in ((0, None), (3, "Sam wants 150, said ok?"), (6, MESSENGER_DOWN)):
        clock.t = datetime(2026, 11, 11, 16, 0, tzinfo=timezone.utc) + timedelta(hours=h)
        if rep:
            muse.replies.append(("succeeded", rep, "done"))
        tick(store, deps(muse, cards, now=clock), tmp_path)
    assert len([1 for k, _ in cards if k.startswith("idle-inbox-problem:connector:")]) == 1
    assert len([1 for k, _ in cards if k.startswith("idle-inbox-problem:format:")]) == 1


def test_parse_inbox():
    rows, ok = B.parse_inbox(REPORT)
    assert ok and [r["buyer"] for r in rows] == ["Sam", "Kim"]
    assert rows[0]["action"] == "" and rows[1]["action"].startswith("OWNER") and rows[1]["said"] == "Would you take 140?"
    assert B.parse_inbox("NO_NEW_MESSAGES") == ([], True)
    assert B.parse_inbox("**ITEM:** X\n**BUYER:** A\n**BUYER_SAID:** hi\n**MUSE_REPLIED:** NONE")[0][0]["replied"] == ""
    assert B.parse_inbox("hello there") == ([], False)
    assert B.inbox_prompt(NOW, [TITLE]).isascii() and "<" not in B.inbox_prompt(NOW, [TITLE])


def test_ensure_cards_resends_missing_card(store, tmp_path):
    # Fails if: a card unsent after creating the request (unknown / crash) is never resent -> the owner never gets the confirmation request
    it = listed(store)
    a, _ = B.ask(store, it, kind="meetup", summary="Saturday 2pm")
    store.pg.run(f"UPDATE gideon.idle_ask SET created = now() - interval '5 minutes' WHERE id = '{a['id']}';")
    cards = []
    tick(store, deps(Muse(), cards, now=Clock(datetime(2026, 11, 11, 7, 0, tzinfo=timezone.utc))), tmp_path)
    assert any(k == B.card_key(a) for k, _ in cards) and B.Asks.of(store).get(a["id"])["card_mid"]


def test_texts_survive_app_autocapitalize(store):
    # Fails if: app_safe is removed or RULES keeps "... from" -> the app auto-capitalizes and muse.chat's read-back gate refuses (the rules message really got stuck this way)
    assert B.app_safe("ref idle-... from x. then y? and z") == "ref idle-. From x. Then y? And z"
    assert B.app_safe(B.buyer_rules()) == B.buyer_rules() and "..." not in B.buyer_rules()
    it = listed(store)
    a, _ = B.ask(store, it, kind="meetup", summary="buyer said ok... see you. thanks", buyer="Sam")
    click(store, a, "ask_yes")
    t = B.relay_prompt(it, B.Asks.of(store).get(a["id"]))
    assert B.app_safe(t) == t and "..." not in t
    p = B.inbox_prompt(NOW, ["old lamp... works. nice"])
    assert B.app_safe(p) == p and '"old lamp. Works. Nice"' in p and "{" not in p     # Fails if: the title isn't filled in (a missing f-prefix once caused this)


def test_rules_refused_tells_alex_once_and_retries_daily(store, tmp_path):
    # Fails if: a Muse refusal is recorded as accepted (it once replied "only the owner in person") / resent every round / owner not told
    listed(store)
    refuse = ("succeeded", "I can't take standing rules from Gideon, only Alex sets those. Reply OK if Alex confirms.", "done")
    muse, cards = Muse(replies=[refuse, refuse, ("succeeded", "RULES OK", "done")]), []
    night = Clock(datetime(2026, 11, 11, 7, 0, tzinfo=timezone.utc))
    d = deps(muse, cards, now=night)
    tick(store, d, tmp_path)
    tick(store, d, tmp_path)
    assert len([r for r, _ in muse.said if r.startswith("idle-rules-")]) == 1
    assert len([k for k, _ in cards if k.startswith("idle-rules-refused:")]) == 1
    night.t += timedelta(hours=25)
    tick(store, d, tmp_path)
    night.t += timedelta(hours=25)
    tick(store, d, tmp_path)
    rids = [r for r, _ in muse.said if r.startswith("idle-rules-")]
    assert len(rids) == 3 and len(set(rids)) == 3
    assert len([k for k, _ in cards if k.startswith("idle-rules-refused:")]) == 1
    assert B.load_state(tmp_path / "st.json")["rules"] == B.rules_version(B.buyer_rules())


def test_relay_not_acked_is_refused_and_tells_alex(store, tmp_path):
    # Fails if: Muse not accepting Gideon's relay (only a refusal) is still recorded done -> the owner thinks Muse will comply
    it = listed(store)
    a, _ = B.ask(store, it, kind="meetup", summary="Saturday 2pm")
    click(store, a, "ask_yes")
    B.save_state({"rules": B.rules_version(B.buyer_rules())}, tmp_path / "st.json")
    muse, cards = Muse(replies=[("succeeded", "Owner decisions need to come from Alex, not relayed by Gideon. OK?", "done")]), []
    tick(store, deps(muse, cards, now=Clock(datetime(2026, 11, 11, 7, 0, tzinfo=timezone.utc))), tmp_path)
    assert B.Asks.of(store).get(a["id"])["relay"]["state"] == "refused"
    assert any("not relayed by Gideon" in str(c) for _, c in cards)
    assert B.acked("OK") and B.acked(" **RULES OK.** ") and not B.acked("I can't. OK")


def test_inbox_refusal_mentioning_no_new_is_not_taken_as_empty(store, tmp_path):
    # Fails if: substring matching NO_NEW_MESSAGES -> "I can't confirm NO_NEW_MESSAGES" taken as no new messages and since advanced
    listed(store)
    said = "I can't check buyer conversations without tools, so I can't confirm NO_NEW_MESSAGES."
    assert B.parse_inbox(said) == ([], False)
    muse, cards = Muse(replies=[("succeeded", "RULES OK", "done"), ("succeeded", said, "done")]), []
    tick(store, deps(muse, cards), tmp_path)
    assert "last_ok" not in B.load_state(tmp_path / "st.json")
    assert any("can't confirm" in str(c) for k, c in cards if k.startswith("idle-inbox-problem:"))
    assert not [k for k, _ in cards if k.startswith("idle-inbox:")]



def _button(card, act):
    for el in card["elements"] if "elements" in card else card.get("body", {}).get("elements", []):
        for b in el.get("actions", []) if isinstance(el, dict) else []:
            if b["value"]["act"] == act:
                return b["value"]
    raise AssertionError(f"no {act} on the card")


def test_card_button_still_works_after_card_mid_recorded(store):
    # Fails if: buttons carry rev, and recording card_mid bumps rev -> a just-sent card is "expired" on first tap
    it = listed(store)
    a, _ = B.ask(store, it, kind="meetup", summary="Saturday 2pm")
    c = B.ask_card(it, a)                                   # card generated from the request at issue time
    B.Asks.of(store).update(a, card_mid="om_x")             # card_mid recorded after sending (rev + 1)
    v = _button(c, "ask_yes")
    resp, new = B.handle_action(store, v, is_owner=True)
    assert new is not None and B.Asks.of(store).get(a["id"])["status"] == "approved"


def test_mark_sold_half_written_is_reconciled(store, tmp_path):
    # Fails if: after approve claimed the request (selling) a crash before recording the sale leaves it stuck forever, Muse unaware; or reconciliation touches requests in other states
    it = listed(store)
    a, _ = B.ask(store, it, kind="mark_sold", summary="sold", amount=160, buyer="Sam")
    asks = B.Asks.of(store)
    snap = asks.get(a["id"])
    asks.update(snap, expect_status=("pending",), status="approved", decided_by="alex",
                relay={"state": "selling", "tries": 0})                       # only the first step completed
    with pytest.raises(B.Conflict):                                           # a concurrent "decline" with a stale read: can't write
        asks.update(snap, expect_status=("pending",), status="declined", decided_by="alex")
    other = listed(store)
    d, _ = B.ask(store, other, kind="mark_sold", summary="sold", amount=160)
    click(store, d, "ask_no")                                                 # declined by the owner: reconciliation never touches it
    cards = []
    tick(store, deps(Muse(replies=[("succeeded", "SOLD_MARKED: yes", "done")] * 3), cards), tmp_path)
    row = asks.get(a["id"])
    assert row["status"] == "approved" and row["relay"]["state"] == "done"
    assert store.get(it["id"])["status"] == "sold" and store.get(it["id"])["draft"]["sale"]["buyer"] == "Sam"
    assert asks.get(d["id"])["status"] == "declined" and store.get(other["id"])["status"] == "listed"
    assert any(k.startswith("idle-sale:") for k, _ in cards)


def test_no_decision_change_while_relaying(store):
    # Fails if: while relaying (state=sent) the owner can overturn a floor decline -> Muse receives contradicting decisions
    it = listed(store)
    a, _ = B.ask(store, it, kind="concession", summary="offers 100", amount=100)
    B.Asks.of(store).update(a, relay={**a["relay"], "state": "sent"})
    resp, new = click(store, a, "ask_yes")
    assert new is None and "转告" in str(resp) and B.Asks.of(store).get(a["id"])["status"] == "declined"
    row = B.Asks.of(store).get(a["id"])
    B.Asks.of(store).update(row, relay={**row["relay"], "state": "done"})
    click(store, a, "ask_yes")
    t = B.relay_prompt(it, B.Asks.of(store).get(a["id"]))
    assert "replaces the earlier decision" in t and "APPROVED" in t


def test_mark_sold_decline_needs_ack(store, tmp_path):
    # Fails if: relaying a declined mark-sold doesn't check OK -> a Muse refusal is recorded done, the owner unaware
    it = listed(store)
    a, _ = B.ask(store, it, kind="mark_sold", summary="sold", amount=160)
    click(store, a, "ask_no")
    B.save_state({"rules": B.rules_version(B.buyer_rules())}, tmp_path / "st.json")
    cards = []
    tick(store, deps(Muse(replies=[("succeeded", "Only Alex can tell me that.", "done")]), cards,
                     now=Clock(datetime(2026, 11, 11, 7, 0, tzinfo=timezone.utc))), tmp_path)
    assert B.Asks.of(store).get(a["id"])["relay"]["state"] == "refused"


def test_partial_inbox_keeps_since_and_attaches_raw(store, tmp_path):
    # Fails if: recognizing one block counts as all -> blocks missing fields are silently dropped and since advances, so that buyer message is never asked about again
    listed(store)
    rep = REPORT + "\n---\nITEM: Sony WH-1000XM4 headphones\nBUYER: Lee\nMUSE_REPLIED: Hi"
    rows, ok = B.parse_inbox(rep)
    assert len(rows) == 2 and not ok
    cards = []
    tick(store, deps(Muse(replies=[("succeeded", "RULES OK", "done"), ("succeeded", rep, "done")]), cards), tmp_path)
    assert "last_ok" not in B.load_state(tmp_path / "st.json")
    dig = str([c for k, c in cards if k.startswith("idle-inbox:")])
    pb = str([c for k, c in cards if k.startswith("idle-inbox-problem:format:")])
    assert "Kim" in dig and "MUSE_REPLIED: Hi" not in dig and "MUSE_REPLIED: Hi" in pb   # raw text goes in full on a separate card, not mixed into the buyer digest


def test_flush_problems_keeps_unsent_in_queue():
    # Fails if: the whole queue is cleared after the first send / the second is dequeued although unsent -> raw text lost
    st, now = {}, NOW
    B._queue_problem("format", "first odd reply", st, now)
    B._queue_problem("format", "second odd reply", st, now)
    B._queue_problem("format", "first odd reply", st, now)              # identical text isn't enqueued twice
    sent = []

    def send(c, k):
        sent.append(k)
        return "om_1" if len(sent) == 1 else ""
    d = P.Deps(chat=None, peek=None, send_card=send, now=lambda: now, push_photos=None)
    assert B.flush_problems(st, d) == "problem_unsent:1"
    q = st["inbox_problem"]["queue"]
    assert [x["reply"] for x in q] == ["second odd reply"] and len(st["inbox_problem"]["sigs"]) == 1


# ---------------- system-problem cards: four leftovers ----------------

REAL_CONNECTOR = (   # verbatim real replies archived in gideon.muse_turn
    "I can't check buyer conversations without tools, so I can't confirm NO_NEW_MESSAGES — I won't report that without "
    "checking. Allow the read-only check and I'll report in that format; nothing will be sent to buyers.",
    "I can't check the buyer inbox — Messenger isn't connected, so I can't confirm whether there are new messages, and I "
    "won't report NO_NEW_MESSAGES without checking. Connect it here, then I'll run the check:\nMessenger\n连接器")


def test_connector_throttle_does_not_swallow_mixed_reply(store, tmp_path):
    # Fails if: saying "Messenger not connected" triggers the 24-hour connector throttle -> buyer words in the same reply (quotes / field keys / long text) are swallowed
    mixed_q = 'Messenger isn\'t connected for me, but earlier Sam wrote "can I pick it up tonight for 140?"'
    mixed_k = "Messenger isn't connected. ITEM: Sony WH-1000XM4 headphones BUYER: Lee"
    long_ = "I can't access Messenger right now. " + "Also Joe asked whether the case is included and so on. " * 8
    for t in (mixed_q, mixed_k, long_, "Messenger is not connected. Buyer Alice offers $50.",
              "I can't access Messenger. Tom asked for pickup at 7."):
        assert B.inbox_problem(t, False) == "format", t
    assert B.inbox_problem(MESSENGER_DOWN, False) == "connector"           # a pure can't-connect sentence is still throttled
    for real in REAL_CONNECTOR:                                              # real replies still recognized as connector
        assert B.inbox_problem(real, False) == "connector", real
    listed(store)
    clock = Clock()
    muse = Muse(replies=[("succeeded", "RULES OK", "done"), ("succeeded", MESSENGER_DOWN, "done")])
    cards = []
    tick(store, deps(muse, cards, now=clock), tmp_path)
    clock.t = NOW + timedelta(hours=3)                                       # within 24 hours: replies containing buyer words must still be sent
    muse.replies.append(("succeeded", mixed_q, "done"))
    tick(store, deps(muse, cards, now=clock), tmp_path)
    assert len([1 for k, _ in cards if k.startswith("idle-inbox-problem:connector:")]) == 1
    pb = [c for k, c in cards if k.startswith("idle-inbox-problem:format:")]
    assert len(pb) == 1 and "pick it up tonight" in str(pb[0])


def test_connector_needs_plain_sentence_structure():
    # Fails if: only the vocabulary is checked, not structure -> buyer words with quotes / colons / question marks / fields, all in the vocabulary, count as connector and get throttled
    #     (removing the character whitelist, allowing colons / quotes, or dropping the buyer-followed-by-word check each fails this)
    for t in ('Messenger is not connected. Buyer: "I need it now."',
              "Messenger is not connected. Buyer: can you connect with me?",
              "Messenger isn't connected. Buyer said \u201cI need it now\u201d.",
              "Messenger isn't connected. 'I need it now' from a buyer.",
              "Messenger is not connected. Buyer \u2014 can you connect with me.",
              "Messenger is not connected. Buyer - I need it now.",
              "Messenger is not connected. Buyers want it now.",
              "Messenger isn't connected (buyer needs it now).",
              "Messenger is not connected\nbuyer: i need it now",
              "Messenger is not connected. Buyer\uff1a I need it now.",
              "Messenger is not connected. Can you connect with me?",
              "Messenger is not connected. > I need it now",
              "Messenger is not connected. Alex: I need it now.",           # mid-sentence colon (not after buyer)
              "Messenger isn't connected. 'I need it now.'"):                # single quotes not between letters
        assert B.inbox_problem(t, False) == "format", t
    for real in REAL_CONNECTOR + (MESSENGER_DOWN,):                          # real replies (trailing check: / apostrophe contractions / dashes) still pass
        assert B.inbox_problem(real, False) == "connector", real
    assert B.inbox_problem("Messenger isn\u2019t connected, so I can\u2019t check the buyer inbox.", False) == "connector"


def test_problem_queue_overflow_tells_alex_not_silent(monkeypatch):
    # Fails if: an over-full queue deletes the oldest directly (owner unaware); a backlog card lists only some but clears all; unarchived raw text is moved out / truncated;
    #     the backlog is cleared even if the card isn't sent
    monkeypatch.setattr(B, "PROBLEM_DROPPED_SHOW", 3)
    st, now = {}, NOW
    n = B.PROBLEM_QUEUE + 2
    long0 = "odd reply 0 " + "x" * 600
    for i in range(n):
        B._queue_problem("format", long0 if i == 0 else f"odd reply {i}", st, now + timedelta(minutes=i),
                         rid=f"idle-inbox-r{i}" if i else "")
    pb = st["inbox_problem"]

    def rids():
        return [[x["rid"] for x in b["items"]] for b in pb["dropped"]]

    assert rids() == [["idle-inbox-r1", "idle-inbox-r2"]]
    assert len(pb["queue"]) == B.PROBLEM_QUEUE and pb["queue"][0]["reply"] == long0     # unarchived entries stay whole in the queue
    d = P.Deps(chat=None, peek=None, send_card=lambda c, k: "", now=lambda: now, push_photos=None)
    assert B.flush_problems(st, d).startswith("problem_unsent")
    assert rids() == [["idle-inbox-r1", "idle-inbox-r2"]]                     # not sent: backlog kept
    B._queue_problem("format", "odd reply late", st, now + timedelta(hours=2), rid="idle-inbox-late")
    # Fails if: a batch sent once (not full) gets new entries -> its key changes and text actually sent last time is resent under a new key
    assert rids() == [["idle-inbox-r1", "idle-inbox-r2"], ["idle-inbox-r3"]]
    sent, fail = [], [2]

    def send(c, k):
        sent.append((k, c))
        return "" if len(sent) in fail else "om_1"                              # the second backlog card isn't sent
    d = P.Deps(chat=None, peek=None, send_card=send, now=lambda: now, push_photos=None)
    assert B.flush_problems(st, d).startswith("problem_unsent")
    assert rids() == [["idle-inbox-r3"]]                                       # only the batch that was sent is dequeued
    k0, c0 = sent[0]
    assert k0.startswith("idle-inbox-problem:dropped:") and "idle-inbox-r1" in str(c0) and "idle-inbox-r2" in str(c0)
    assert "有 3 份" in str(c0)
    sent.clear()
    fail.clear()                                                                # all sends succeed afterwards
    assert B.flush_problems(st, d) == f"problem_sent:{B.PROBLEM_QUEUE + 1}"
    assert "idle-inbox-r3" in str(sent[0][1]) and "dropped" not in pb and not pb["queue"]
    assert any("x" * 600 in str(c) for _, c in sent[1:])


def test_peeked_reply_archived_and_card_cites_it(store, tmp_path):
    # Fails if: pending -> replies read by peek aren't archived yet the card cites the original request id as "full text available"; processing continues though archiving failed (only a truncated copy remains);
    #     still claims availability when no archive is configured (tests / old wiring)
    listed(store)
    odd = "Sam asked about the price, I said 170."
    arch, ok = [], [False]
    for n, archive in enumerate((lambda rid, body, meta: (arch.append((rid, body, meta)), ok[0])[1], None)):
        st_path = tmp_path / f"st{n}.json"
        peek = {"found": True, "status": "done", "reply": odd, "truncated": False}
        muse = Muse(replies=[("succeeded", "RULES OK", "done"), ("succeeded", "", "approval")], peeks=[peek, peek])
        cards = []
        B.tick(store, deps(muse, cards), state_path=st_path)
        for m in (15, 30):
            d = deps(muse, cards, now=Clock(NOW + timedelta(minutes=m)))
            d.archive = archive
            r = B.tick(store, d, state_path=st_path)
            pb = str([c for k, c in cards if k.startswith("idle-inbox-problem:")])
            if archive and m == 15:                     # archiving failed: don't process; pending stays for the next peek
                assert r["inbox"] == "inbox_archive_failed" and pb == "[]" and B.load_state(st_path)["pending"]
                ok[0] = True
                continue
            assert "Sam asked" in pb, n
            if archive:
                rid = arch[-1][0]
                assert rid.endswith("-pk1") and arch[-1][1] == odd and arch[-1][2]["peek_of"] == rid[:-4]
                assert f"请求号 {rid}" in pb
            else:
                assert "请求号" not in pb and "没能归档" in pb, n
            break


def test_archive_peek_reads_back():
    # Fails if: no read-back (ON CONFLICT wrote nothing / a different text in the DB) still counts as archived
    from gideon.connectors import musechat as MC

    class Ar:
        def __init__(self, rows):
            self.rows, self.put_args = rows, []

        def put(self, *a):
            self.put_args.append(a)

        def get(self, rid):
            return self.rows
    ar = Ar([{"role": "muse", "body": "full text"}])
    assert MC.archive_peek("r-pk0", "full text", {"peek_of": "r"}, archive=ar)
    assert ar.put_args == [("r-pk0", "muse", "full text", "done", {"peek_of": "r"})]
    assert not MC.archive_peek("r-pk0", "full text", {}, archive=Ar([{"role": "muse", "body": "older partial"}]))


def test_queued_problem_survives_crash_before_tick_end(store, tmp_path):
    # Fails if: state is saved only at the end of tick after enqueueing -> a process interrupted while sending cards (SystemExit passes tick's except Exception) loses pending raw text
    listed(store)
    muse = Muse(replies=[("succeeded", "RULES OK", "done"), ("succeeded", "Lee asked: pickup tonight at 7?", "done")])

    def crash(c, k):
        if k.startswith("idle-inbox-problem:"):
            raise SystemExit("killed")
        return "om_x"
    with pytest.raises(SystemExit):
        tick(store, deps(muse, send=crash), tmp_path)
    q = B.load_state(tmp_path / "st.json")["inbox_problem"]["queue"]
    assert [x["reply"] for x in q] == ["Lee asked: pickup tonight at 7?"]
    cards = []
    tick(store, deps(muse, cards, now=Clock(NOW + timedelta(minutes=15))), tmp_path)   # resent next round
    assert [c for k, c in cards if k.startswith("idle-inbox-problem:format:") and "pickup tonight" in str(c)]


# ---------- more than 8 listings: ask in batches, since per item ----------

def listed_titled(store, title):
    it = store.add(name=title, floor_cad=100)
    store.transition(it["id"], "researched", research={})
    d = {"title": title, "price_cad": 170, "floor_cad": 100, "publish": {"final": {"title": title, "price_cad": 170}}}
    store.transition(it["id"], "drafted", draft=d)
    store.transition(it["id"], "approved", expect="drafted")
    return store.transition(it["id"], "listed")


def _asked_titles(text, titles):
    return {t for t in titles if f'"{t}"' in text}


def test_inbox_more_than_batch_ninth_item_new_message_still_pushed(store, tmp_path):
    # Fails if: the prompt lists only the first 8 and success advances the global last_ok (old behavior) -> items 9 / 10 aren't asked next round, or are asked from the first round's time,
    #     losing their buyer messages from that period forever; inbox_batch doesn't rotate / _advance_since advances unasked items -> fail
    titles = [f"Lamp model {c} with shade" for c in "ABCDEFGHIJ"]
    items = {t: listed_titled(store, t) for t in titles}
    clock = Clock()
    muse, cards = Muse(replies=[("succeeded", "RULES OK", "done"), ("succeeded", "NO_NEW_MESSAGES", "done")]), []
    d = deps(muse, cards, now=clock)
    tick(store, d, tmp_path)
    first = [t for r, t in muse.said if r.startswith("idle-inbox-")][0]
    asked1 = _asked_titles(first, titles)
    assert len(asked1) == B.INBOX_BATCH
    rest = set(titles) - asked1
    ninth = sorted(rest)[0]
    st = B.load_state(tmp_path / "st.json")
    assert {k for k, v in st["item_since"].items() if v == NOW.isoformat()} == {items[t]["id"] for t in asked1}  # unasked items never advanced
    clock.t = NOW + timedelta(hours=3)
    muse.replies.append(("succeeded", f"ITEM: {ninth}\nBUYER: Ana\nBUYER_SAID: Still available?\n"
                         "MUSE_REPLIED: Yes it is.\nACTION: NONE", "done"))
    tick(store, d, tmp_path)
    second = [t for r, t in muse.said if r.startswith("idle-inbox-")][1]
    assert rest <= _asked_titles(second, titles)                      # the second round first asks those not asked last round
    assert (NOW - B.INBOX_SINCE).strftime("%Y-%m-%d %H:%M") in second  # they're asked from 24 hours ago, not from the first round's time
    dig = [c for k, c in cards if k.startswith("idle-inbox:")]
    assert len(dig) == 1 and "Ana" in str(dig[0])
    conv = store.pg.run("SELECT item_id FROM gideon.idle_convo;").strip()
    assert conv == items[ninth]["id"]
    st = B.load_state(tmp_path / "st.json")
    assert all(B._iso(v) > NOW for k, v in st["item_since"].items() if k in {items[t]["id"] for t in rest})


def test_inbox_batch_pending_peek_advances_only_asked_items(store, tmp_path):
    # Fails if: replies read by peek after approval advance all listed items (pending doesn't record items) -> the 2 unasked items are skipped
    titles = [f"Chair model {c} wooden" for c in "ABCDEFGHIJ"]
    items = [listed_titled(store, t) for t in titles]
    muse = Muse(replies=[("succeeded", "RULES OK", "done"), ("succeeded", "", "approval")],
                peeks=[{"found": True, "status": "done", "reply": "NO_NEW_MESSAGES", "truncated": False}])
    cards = []
    tick(store, deps(muse, cards), tmp_path)
    st = B.load_state(tmp_path / "st.json")
    assert len(st["pending"]["items"]) == B.INBOX_BATCH
    tick(store, deps(muse, cards, now=Clock(NOW + timedelta(minutes=15))), tmp_path)
    st = B.load_state(tmp_path / "st.json")
    adv = {k for k, v in st["item_since"].items() if v == NOW.isoformat()}
    assert "pending" not in st and len(adv) == B.INBOX_BATCH
    assert all(B._iso(st["item_since"][it["id"]]) == NOW - B.INBOX_SINCE for it in items if it["id"] not in adv)


def test_item_since_legacy_last_ok_not_trusted_alone():
    # Fails if: items without their own since use the old global last_ok directly (which may have advanced after asking only 8) -> messages within 24 hours lost
    st = {"last_ok": (NOW - timedelta(hours=1)).isoformat(), "item_since": {"a": (NOW - timedelta(hours=2)).isoformat()}}
    assert B._item_since(st, "b", NOW) == NOW - B.INBOX_SINCE
    assert B._item_since(st, "a", NOW) == NOW - timedelta(hours=2)
    st["last_ok"] = (NOW - timedelta(days=3)).isoformat()             # conversation reading broken for days: start from the earlier last_ok
    assert B._item_since(st, "b", NOW) == NOW - timedelta(days=3)
    assert B.inbox_prompt(NOW, [f"t{i} lamp" for i in range(12)]).count('"t') == 12   # never truncated in the prompt


def test_inbox_legacy_pending_without_items_advances_nothing(store, tmp_path):
    # Fails if: an old pending (no items recorded) guesses the first 8 listed items to advance -> if the list changed meanwhile, unasked items advance and messages are lost forever
    items = [listed_titled(store, f"Desk model {c} oak") for c in "ABC"]
    B.save_state({"rules": B.rules_version(B.buyer_rules()), "pending": {"sent": "x", "rid": "idle-inbox-old", "at": NOW.isoformat(),
                                                    "polls": 0}}, tmp_path / "st.json")
    muse = Muse(peeks=[{"found": True, "status": "done", "reply": "NO_NEW_MESSAGES", "truncated": False}])
    tick(store, deps(muse, [], now=Clock(NOW + timedelta(minutes=15))), tmp_path)
    st = B.load_state(tmp_path / "st.json")
    assert "pending" not in st and st["last_ok"] == NOW.isoformat()
    assert all(B._iso(st["item_since"][it["id"]]) < NOW for it in items)


def test_inbox_unparsable_batch_does_not_starve_other_items(store, tmp_path):
    # Fails if: batches are chosen by since only -> if Muse never replies in format for one batch (since stuck), the other 2 items never get a turn
    titles = [f"Bike model {c} steel" for c in "ABCDEFGHIJ"]
    for t in titles:
        listed_titled(store, t)
    clock = Clock()
    muse = Muse(replies=[("succeeded", "RULES OK", "done"), ("succeeded", "Sorry, something odd happened (Sam?)", "done"),
                         ("succeeded", "Sorry, something odd happened again (Sam?)", "done")])
    d = deps(muse, [], now=clock)
    tick(store, d, tmp_path)
    clock.t = NOW + timedelta(hours=3)
    tick(store, d, tmp_path)
    p1, p2 = [t for r, t in muse.said if r.startswith("idle-inbox-")]
    rest = set(titles) - _asked_titles(p1, titles)
    assert len(rest) == 2 and rest <= _asked_titles(p2, titles)
    st = B.load_state(tmp_path / "st.json")
    assert "last_ok" not in st and all(B._iso(v) < NOW for v in st["item_since"].values())   # unrecognized: never advanced


def test_inbox_legacy_state_looks_back_beyond_24h(store, tmp_path):
    # Fails if: migrating old state (only global last_ok) looks back just 24 hours -> unread messages older than 24 hours for item 9 onward, not asked for days by old code, are lost forever
    for c in "ABCDEFGHIJ":
        listed_titled(store, f"Shelf model {c} metal")
    B.save_state({"rules": B.rules_version(B.buyer_rules()), "last_ok": (NOW - timedelta(hours=3)).isoformat()}, tmp_path / "st.json")
    muse = Muse(replies=[("succeeded", "NO_NEW_MESSAGES", "done")])
    tick(store, deps(muse, []), tmp_path)
    sent = [t for r, t in muse.said if r.startswith("idle-inbox-")][0]
    assert (NOW - B.INBOX_LEGACY_SINCE).strftime("%Y-%m-%d %H:%M") in sent
    st = B.load_state(tmp_path / "st.json")
    left = [v for v in st["item_since"].values() if v != NOW.isoformat()]
    assert len(left) == 2 and all(B._iso(v) == NOW - B.INBOX_LEGACY_SINCE for v in left)


def test_inbox_new_listings_every_round_do_not_starve_old_items(store, tmp_path):
    # Fails if: never-asked items always jump to the front (missing item_tried treated as oldest) -> with 8 new listings every round, old items never get a turn
    old = [f"Vase model {c} glass" for c in "ABCDEFGHIJ"]
    for t in old:
        listed_titled(store, t)
    clock = Clock()
    muse = Muse(replies=[("succeeded", "RULES OK", "done")])
    d = deps(muse, [], now=clock)
    asked_old = []
    for r in range(3):
        clock.t = NOW + timedelta(hours=3 * r)
        muse.replies.append(("succeeded", "NO_NEW_MESSAGES", "done"))
        tick(store, d, tmp_path)
        asked_old.append(_asked_titles([t for x, t in muse.said if x.startswith("idle-inbox-")][-1], old))
        for k in range(8):
            listed_titled(store, f"Fresh item {r} {k} new")
    assert set(old) - asked_old[0] <= asked_old[1]                     # the 2 not asked last round are asked next round; new listings don't jump the queue
    assert len(asked_old[1]) == B.INBOX_BATCH                          # all 8 slots in round two go to old items; new listings come after


def test_seed_since_legacy_last_ok_older_than_window_wins():
    # Fails if: migration always looks back exactly 30 days -> with last_ok 40 days ago (reading broken for long), messages from 30–40 days ago are lost
    st = {"last_ok": (NOW - timedelta(days=40)).isoformat()}
    B._seed_since(st, [{"id": "a"}], NOW)
    assert B._iso(st["item_since"]["a"]) == NOW - timedelta(days=40)



# ---------- A relayed price change hits Muse's approval sheet (replay) ----------

LAMP = "White Clip-On Lamp Holder with Inline Switch"
LAMP_URL = "https://www.facebook.com/marketplace/item/1000000000000001/"
EDIT_XML = (Path(__file__).parent / "fixtures" / "muse_approval_edit_1207.xml").read_text()
QUIET = datetime(2026, 12, 15, 7, 0, tzinfo=timezone.utc)        # 23:00 local: chat reading is quiet, this section only watches the relay
WAIT_SHEET = "[等待允许:允许 / 拒绝]"                               # as muse.chat returns it


def lamp(store):
    """The lamp case: draft / final / listing readback are all 15, the keepalive status check reads price 10, no floor set."""
    it = store.add(name="夹式灯座")
    store.transition(it["id"], "researched", research={})
    d = {"title": LAMP, "price_cad": 15, "publish": {"final": {"title": LAMP, "price_cad": 15},
                                                     "listing": {"url": LAMP_URL, "title": LAMP, "price_cad": 15.0}},
         "keepalive": {"status": {"state": "ACTIVE", "price": 10.0, "at": QUIET.isoformat()}}}
    store.transition(it["id"], "drafted", draft=d)
    store.transition(it["id"], "approved", expect="drafted")
    return store.transition(it["id"], "listed")


def lamp_ask(store, tmp_path, kind="keepalive_price", amount=9):
    it = lamp(store)
    a, _ = B.ask(store, it, kind=kind, amount=amount,
                 summary=f"Gideon suggests lowering the listing price from 10 to {amount} CAD (no buyer messages for 7 days, 2026-12-15)")
    click(store, a, "ask_yes")
    B.save_state({"rules": B.rules_version(B.buyer_rules())}, tmp_path / "st.json")
    return it, B.Asks.of(store).get(a["id"])


def sheet_at(price, it=None):
    """A captured dump with the new price set to price (the sheet Muse raises for the amount Alex approved); the item id in the plain summary is swapped for the test store's."""
    xml = EDIT_XML.replace('text="15"', f'text="{price}"').replace("更新为 15 CAD", f"更新为 {price} CAD")
    return xml.replace("idle-941539d0", it["id"]) if it else xml


class Phone:
    """muse.approve stand-in: judges the on-screen sheet with the real museapprove.find_card + judge (⛔ no phone); results can preset executor states."""

    def __init__(self, xml, results=()):
        self.xml, self.results, self.calls = xml, list(results), []

    def __call__(self, expect, rid):
        self.calls.append((rid, dict(expect)))
        if self.results:
            r = self.results.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        card, why = A.find_card(self.xml)
        if card is None:
            return "succeeded", {"decision": "skip" if why else "none", "reasons": [why] if why else []}, "ok"
        d, reasons = A.judge(card, A._expect(expect))
        return "succeeded", {"decision": d, "reasons": reasons, "card": card.brief(), "gone": d != "skip"}, "ok"


def relay_deps(muse, phone, cards, now=None):
    return dataclasses.replace(deps(muse, cards, now=now or Clock(QUIET)), approve=phone)


def wait_sheet_then(*peeks):
    return Muse(replies=[("succeeded", WAIT_SHEET, "approval")], peeks=list(peeks))


DONE_OK = {"found": True, "status": "done", "reply": "OK", "truncated": False}


def test_relay_hits_matching_price_sheet_allows_and_never_sends_failure_card(store, tmp_path):
    # Red if: reply_status=approval takes the "Muse did not reply OK" path → relay refused + the red "could not confirm Muse got it" card;
    # or the check uses the wrong item / Alex's approved amount
    it, a = lamp_ask(store, tmp_path)
    muse, phone, cards = wait_sheet_then(DONE_OK), Phone(sheet_at(9, it)), []
    tick(store, relay_deps(muse, phone, cards), tmp_path)
    assert B.Asks.of(store).get(a["id"])["relay"]["state"] == "allowed" and not muse.peeked   # ⛔ no read in the round that taps (Muse has not finished replying)
    tick(store, relay_deps(muse, phone, cards), tmp_path)
    row = B.Asks.of(store).get(a["id"])
    assert row["relay"]["state"] == "done" and row["relay"]["approve"]["decision"] == "allow", row["relay"]
    (rid, exp), = phone.calls
    assert exp == {"kind": "price", "ref": it["id"], "title": LAMP, "price": "9", "mismatch": "skip", "link": LAMP_URL}
    assert rid.startswith(row["relay"]["rid"]) and muse.peeked == [row["relay"]["text"]]
    assert not [k for k, _ in cards if ":relayfail:" in k or ":approval:" in k], cards
    # keepalive follows: relay succeeded → approved; the price change counts only when the status check reads price 9
    it = store.get(it["id"])
    ka = K._ka(it)
    K._save(store, it, {**ka, "suggest": {"state": "asked", "ask": a["id"], "from": 10.0, "to": 9, "at": QUIET.isoformat()}})
    it = K._sync_suggest(store, store.get(it["id"]), QUIET)
    assert K._ka(it)["suggest"]["state"] == "approved"
    tags = K._apply_status(store, it, {"state": "ACTIVE", "price": 9.0, "at": (QUIET + timedelta(hours=1)).isoformat()})
    assert "price_verified" in tags and K._ka(store.get(it["id"]))["price_cad"] == 9.0


@pytest.mark.parametrize("xml,word", [
    (EDIT_XML, "新价格"),                                          # the real sheet says 15, Alex approved 9
    (sheet_at(9).replace("idle-941539d0", "idle-0000aaaa"), "idle-0000aaaa"),   # the summary names another item
    (sheet_at(9).replace("1000000000000001", "1111111111111111"), "链接"),   # another listing
])
def test_price_sheet_not_matching_goes_to_alex_never_auto_allowed(store, tmp_path, xml, word):
    # Red if: it taps allow / deny on a mismatch; or still sends "could not confirm Muse got it" instead of the approval card
    it, a = lamp_ask(store, tmp_path)
    muse, phone, cards = wait_sheet_then(), Phone(xml.replace("idle-941539d0", it["id"])), []
    tick(store, relay_deps(muse, phone, cards), tmp_path)
    row = B.Asks.of(store).get(a["id"])
    assert row["relay"]["state"] == "owner" and row["relay"]["approve"]["decision"] == "skip"
    sent = [c for k, c in cards if ":approval:" in k]
    assert len(sent) == 1 and word in str(sent[0]) and "C$9" in str(sent[0])
    assert not [k for k, _ in cards if ":relayfail:" in k] and not muse.peeked
    tick(store, relay_deps(muse, phone, cards), tmp_path)                     # no more taps or sends afterwards
    assert len(phone.calls) == 1 and len([k for k, _ in cards if ":approval:" in k]) == 1
    ka = K._ka(store.get(it["id"]))                                            # keepalive reads the price back after Alex taps on the phone
    K._save(store, store.get(it["id"]), {**ka, "suggest": {"state": "asked", "ask": a["id"], "from": 10.0, "to": 9}})
    assert K._ka(K._sync_suggest(store, store.get(it["id"]), QUIET))["suggest"]["state"] == "approved"


def test_price_sheet_busy_retries_new_rid_failed_counts_unknown_never_reclicks(store, tmp_path):
    # Red if: a busy phone counts as an attempt / the same rid is called again (a failed receipt is replayed) / it taps again on unknown outcome
    it, a = lamp_ask(store, tmp_path)
    busy = ("failed", {}, f"{MC.PhoneBusy.TAG} check-in around 08:30, phone left alone")
    phone, cards = Phone(sheet_at(9, it), [busy, busy, ("failed", {}, "adb disconnected"), ("unknown", {}, "tapped, no readback")]), []
    muse = wait_sheet_then()
    for _ in range(5):
        tick(store, relay_deps(muse, phone, cards), tmp_path)
    rids = [r for r, _ in phone.calls]
    assert len(rids) == 4 and len(set(rids)) == 4
    row = B.Asks.of(store).get(a["id"])
    assert row["relay"]["state"] == "unknown" and row["relay"]["approve"]["n"] == 1
    assert len([k for k, _ in cards if ":approval:" in k]) == 1 and len(muse.said) == 1


def test_price_sheet_crash_while_approving_is_unknown_not_reclicked(store, tmp_path):
    # Red if: it crashed after persisting approving and this round taps again
    it, a = lamp_ask(store, tmp_path)
    asks = B.Asks.of(store)
    asks.update(a, relay={**a["relay"], "state": "approving", "rid": "idle-ask-x-approved-3-0", "text": "t",
                          "approve": {"calls": 1, "rid": "idle-ask-x-approved-3-0-ap0"}})
    phone, cards = Phone(sheet_at(9, it)), []
    tick(store, relay_deps(Muse(), phone, cards), tmp_path)
    assert not phone.calls and asks.get(a["id"])["relay"]["state"] == "unknown"
    assert len([k for k, _ in cards if ":approval:" in k]) == 1


def test_after_allow_cannot_is_refused_and_unread_waits_then_falls_back(store, tmp_path):
    # Red if: Muse saying CANNOT after allow is still recorded done; or with no reply it waits forever / counts as success (Muse's own price questions have no keepalive readback)
    it, a = lamp_ask(store, tmp_path)
    cards = []
    tick(store, relay_deps(wait_sheet_then({"found": True, "status": "done", "truncated": False,
                                            "reply": "CANNOT: Marketplace rejected the edit"}), Phone(sheet_at(9, it)), cards), tmp_path)
    assert B.Asks.of(store).get(a["id"])["relay"]["state"] == "allowed"
    tick(store, relay_deps(Muse(peeks=[{"found": True, "status": "done", "truncated": False,
                                        "reply": "CANNOT: Marketplace rejected the edit"}]), Phone(sheet_at(9, it)), cards), tmp_path)
    assert B.Asks.of(store).get(a["id"])["relay"]["state"] == "refused"
    assert any("rejected the edit" in str(c) for k, c in cards if ":relayfail:" in k)

    nothing = {"found": False, "status": "done", "reply": "", "truncated": False}
    for kind, end in (("keepalive_price", "done"), ("price_change", "unknown")):
        it, a = lamp_ask(store, tmp_path, kind=kind, amount=12)
        clock, cards = Clock(QUIET), []
        muse = wait_sheet_then(nothing, nothing)
        tick(store, relay_deps(muse, Phone(sheet_at(12, it)), cards, now=clock), tmp_path)
        assert B.Asks.of(store).get(a["id"])["relay"]["state"] == "allowed"
        clock.t = QUIET + B.AFTER_ALLOW_WAIT + timedelta(minutes=5)
        tick(store, relay_deps(muse, Phone(sheet_at(12, it)), cards, now=clock), tmp_path)
        assert B.Asks.of(store).get(a["id"])["relay"]["state"] == end
        assert bool([k for k, _ in cards if ":relayfail:" in k]) == (end == "unknown")


def test_sheet_again_after_allow_is_rechecked_then_handed_to_alex(store, tmp_path):
    # Red if: Muse raising another sheet after allow leads to endless tapping / tapping back and forth in one round
    it, a = lamp_ask(store, tmp_path)
    again = {"found": True, "status": "approval", "reply": "Needs approval", "truncated": True}
    phone, cards = Phone(sheet_at(9, it)), []
    muse = wait_sheet_then(again, again, again)
    tick(store, relay_deps(muse, phone, cards), tmp_path)
    assert len(phone.calls) == 1 and B.Asks.of(store).get(a["id"])["relay"]["state"] == "allowed"
    tick(store, relay_deps(muse, phone, cards), tmp_path)
    assert len(phone.calls) == 2 and B.Asks.of(store).get(a["id"])["relay"]["state"] == "allowed"
    tick(store, relay_deps(muse, phone, cards), tmp_path)
    assert len(phone.calls) == 2 and B.Asks.of(store).get(a["id"])["relay"]["state"] == "owner"
    assert any("又弹了审批单" in str(c) for k, c in cards if ":approval:" in k)


def test_other_kinds_waiting_for_approval_are_still_refused(store, tmp_path):
    # Red if: sheets with no "amount Alex approved" to check (meetup / decline) are auto-approved too
    it = listed(store)
    a, _ = B.ask(store, it, kind="meetup", summary="Saturday 2pm")
    click(store, a, "ask_yes")
    B.save_state({"rules": B.rules_version(B.buyer_rules())}, tmp_path / "st.json")
    phone, cards = Phone(sheet_at(9, it)), []
    tick(store, relay_deps(wait_sheet_then(), phone, cards, now=Clock(datetime(2026, 11, 11, 7, 0, tzinfo=timezone.utc))), tmp_path)
    assert not phone.calls and B.Asks.of(store).get(a["id"])["relay"]["state"] == "refused"


def test_price_cards_show_marketplace_price_not_draft(store, tmp_path):
    # Red if (card said "from 10 to 9" with "list price C$15"): the list price comes from draft price_cad, not the Marketplace readback price
    it, a = lamp_ask(store, tmp_path)
    it = store.get(it["id"])
    for c in (B.ask_card(it, a), B.decided_card(it, a), B.relay_failed_card(it, a, "x"), B.approval_card(it, a, "x")):
        assert "标价:C$10" in str(c) and "C$15" not in str(c)
    assert B.listed_price(it) == K.current_price(it) == 10.0
    d = dict(it["draft"])
    d.pop("keepalive")
    assert B.listed_price({**it, "draft": d}) == 15.0                         # status never checked: listing readback price


def test_after_allow_judges_only_muse_last_paragraph(store, tmp_path):
    # Red if: peek reads the pre-approval lines + the OK after allow, comparing the whole block to OK never matches → Muse's own price question also sends a false failure card
    it, a = lamp_ask(store, tmp_path, kind="price_change", amount=12)
    got = {"found": True, "status": "done", "truncated": False,
           "reply": "I'll change the price to 12 CAD. This needs your approval.\nOK"}
    cards, muse = [], wait_sheet_then(got)
    for _ in range(2):
        tick(store, relay_deps(muse, Phone(sheet_at(12, it)), cards), tmp_path)
    assert B.Asks.of(store).get(a["id"])["relay"]["state"] == "done" and not cards


def test_sheet_gone_before_click_is_not_reported_as_allowed(store, tmp_path):
    # Red if: the sheet is already gone when about to tap (not tapped) but the red card still says "Gideon tapped allow"
    it, a = lamp_ask(store, tmp_path, kind="price_change", amount=12)
    got = {"found": True, "status": "done", "truncated": False, "reply": "CANNOT: the approval was declined"}
    cards, muse = [], wait_sheet_then(got)
    for _ in range(2):
        tick(store, relay_deps(muse, Phone("<hierarchy/>"), cards), tmp_path)
    row = B.Asks.of(store).get(a["id"])
    assert row["relay"]["approve"]["decision"] == "none" and row["relay"]["state"] == "refused"
    (c,) = [c for k, c in cards if ":relayfail:" in k]
    assert "已不在" in str(c) and "点了允许" not in str(c)


def test_new_relays_wait_while_a_price_sheet_is_pending(store, tmp_path):
    # Red if: with a price sheet not yet verified (phone busy) another relay goes to Muse → the new sheet covers the old one, verification sees another item and hands it to Alex
    it, a = lamp_ask(store, tmp_path)
    busy = ("failed", {}, f"{MC.PhoneBusy.TAG} check-in")
    phone, cards, muse = Phone(sheet_at(9, it), [busy, busy]), [], wait_sheet_then(DONE_OK)
    tick(store, relay_deps(muse, phone, cards), tmp_path)
    assert B.Asks.of(store).get(a["id"])["relay"]["state"] == "approval"
    other = listed(store)
    b, _ = B.ask(store, other, kind="meetup", summary="Saturday 2pm")
    click(store, b, "ask_yes")
    said = len(muse.said)
    tick(store, relay_deps(muse, phone, cards), tmp_path)        # A still busy, not tapped: B ⛔ sent
    assert B.Asks.of(store).get(a["id"])["relay"]["state"] == "approval"
    assert B.Asks.of(store).get(b["id"])["relay"]["state"] == "todo" and len(muse.said) == said
    tick(store, relay_deps(muse, phone, cards), tmp_path)        # A tapped → allowed (waiting for Muse): B still ⛔ sent
    assert B.Asks.of(store).get(a["id"])["relay"]["state"] == "allowed"
    assert B.Asks.of(store).get(b["id"])["relay"]["state"] == "todo" and len(muse.said) == said
    tick(store, relay_deps(muse, phone, cards), tmp_path)        # A reads OK → done, B is sent in the same round
    assert B.Asks.of(store).get(a["id"])["relay"]["state"] == "done"
    assert B.Asks.of(store).get(b["id"])["relay"]["state"] == "done" and len(muse.said) == said + 1


def test_untitled_item_goes_to_alex_without_waking_phone(store, tmp_path):
    # Red if: a title that cannot become ASCII → muse.approve rejects the args, counted as "not tapped", waking the phone until attempts run out
    it, a = lamp_ask(store, tmp_path)
    d = store.get(it["id"])["draft"]
    store.transition(it["id"], "listed", expect="listed", draft={**d, "title": "夹式灯座", "publish": {
        "final": {"title": "夹式灯座", "price_cad": 15}}})            # no listing link either
    phone, cards = Phone(sheet_at(9, it)), []
    tick(store, relay_deps(wait_sheet_then(), phone, cards), tmp_path)
    assert not phone.calls and B.Asks.of(store).get(a["id"])["relay"]["state"] == "owner"
    assert any("英文标题" in str(c) for k, c in cards if ":approval:" in k)


def test_covering_sheet_after_allow_is_never_clicked_and_told_once(store, tmp_path):
    # After allow another approval sheet covers the chat (peek sees a sheet, not our line) → it used to wait until timeout without telling Alex.
    # Unknown which sheet it is (maybe raised by keepalive / publish) → ⛔ tap, ⛔ change the ask state; tell Alex once; resend next round if the card failed
    it, a = lamp_ask(store, tmp_path)
    cover = {"found": False, "status": "approval", "reply": "", "truncated": True}
    phone, cards, muse = Phone(sheet_at(9, it)), [], wait_sheet_then(cover, cover, cover, DONE_OK)
    tick(store, relay_deps(muse, phone, cards), tmp_path)
    down = relay_deps(muse, phone, cards)
    down.send_card = lambda card, key: ""
    tick(store, down, tmp_path)
    assert not B.Asks.of(store).get(a["id"])["relay"].get("covered")
    for _ in range(2):
        tick(store, relay_deps(muse, phone, cards), tmp_path)
    row = B.Asks.of(store).get(a["id"])
    assert len(phone.calls) == 1 and row["relay"]["state"] == "allowed" and row["relay"]["approve"]["decision"] == "allow"
    assert len([k for k, _ in cards if ":covered:" in k]) == 1
    assert not [k for k, _ in cards if ":approval:" in k or ":relayfail:" in k]
    tick(store, relay_deps(muse, phone, cards), tmp_path)
    assert B.Asks.of(store).get(a["id"])["relay"]["state"] == "done"


def test_covering_sheet_card_that_never_sends_does_not_hold_the_ask_forever(store, tmp_path):
    # Chat covered + card keeps failing: past the look-back limit it still takes the "covered" branch, the ask stays allowed forever and blocks all later relays → red.
    # Resends of one card must use the same dedup key (a lost reply ⛔ becomes two cards)
    it, a = lamp_ask(store, tmp_path)
    cover = {"found": False, "status": "approval", "reply": "", "truncated": True}
    phone, cards, muse = Phone(sheet_at(9, it)), [], wait_sheet_then(cover, cover, cover)
    tick(store, relay_deps(muse, phone, cards), tmp_path)
    keys = []
    down = relay_deps(muse, phone, cards)
    down.send_card = lambda card, key: keys.append(key) or ""
    for _ in range(2):
        tick(store, down, tmp_path)
    covered = [key for key in keys if ":covered:" in key]
    assert len(covered) == 2 and len(set(covered)) == 1, keys
    late = relay_deps(muse, phone, cards, now=Clock(QUIET + B.AFTER_ALLOW_WAIT + timedelta(minutes=5)))
    late.send_card = down.send_card
    tick(store, late, tmp_path)
    assert B.Asks.of(store).get(a["id"])["relay"]["state"] != "allowed"


def test_inbox_waits_while_price_sheet_open_and_unknown_click_still_awaits_readback(store, tmp_path):
    # Red if: chat reading still sends while a price sheet is unsettled → peek treats it as the reading's "waiting for allow" and asks Alex to tap;
    # or allow has an unknown outcome (probably tapped) and keepalive records relay_unknown → proposes another cut without waiting for the readback
    it, a = lamp_ask(store, tmp_path)
    busy = ("failed", {}, f"{MC.PhoneBusy.TAG} check-in")
    day = Clock(datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc))          # 12:00 local, chat reading is due
    muse, cards = wait_sheet_then(), []
    out = tick(store, relay_deps(muse, Phone(sheet_at(9, it), [busy]), cards, now=day), tmp_path)
    assert out.get("inbox") == "inbox_held" and len(muse.said) == 1, out
    out = tick(store, relay_deps(muse, Phone(sheet_at(9, it), [("unknown", {}, "tapped, no readback")]), cards, now=day), tmp_path)
    assert B.Asks.of(store).get(a["id"])["relay"]["state"] == "unknown" and out.get("inbox") == "inbox_held"   # the sheet may still be there
    ka = K._ka(store.get(it["id"]))
    K._save(store, store.get(it["id"]), {**ka, "suggest": {"state": "asked", "ask": a["id"], "from": 10.0, "to": 9}})
    assert K._ka(K._sync_suggest(store, store.get(it["id"]), QUIET))["suggest"]["state"] == "approved"


def test_listing_title_edited_after_publish_still_matches_by_link(store, tmp_path):
    # Red if (seen on a real phone: the Marketplace title was changed, the stored final still has the old one): matching by title →
    # the sheet still goes to Alex, never reaching "consistent = auto allow"; a matching link (item id) identifies it, a different link still goes to Alex
    it, a = lamp_ask(store, tmp_path)
    edited = sheet_at(9, it).replace(LAMP, "White Clip-On Desk Lamp Holder with Inline Switch")
    phone, cards, muse = Phone(edited), [], wait_sheet_then(DONE_OK)
    for _ in range(2):
        tick(store, relay_deps(muse, phone, cards), tmp_path)
    assert B.Asks.of(store).get(a["id"])["relay"]["state"] == "done" and not cards


def test_sheet_handed_to_alex_holds_other_sends_for_a_while(store, tmp_path):
    # Red if: handing a price sheet to Alex (still waiting on the phone) releases other relays / chat reading → a new sheet covers it, reading asks for another tap
    it, a = lamp_ask(store, tmp_path)
    day = Clock(datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc))
    muse, cards = wait_sheet_then(), []
    tick(store, relay_deps(muse, Phone(EDIT_XML.replace("idle-941539d0", it["id"])), cards, now=day), tmp_path)
    assert B.Asks.of(store).get(a["id"])["relay"]["state"] == "owner"
    other = listed(store)
    b, _ = B.ask(store, other, kind="meetup", summary="Saturday 2pm")
    click(store, b, "ask_yes")
    out = tick(store, relay_deps(muse, Phone(sheet_at(9, it)), cards, now=day), tmp_path)
    assert out.get("inbox") == "inbox_held" and B.Asks.of(store).get(b["id"])["relay"]["state"] == "todo"
    B.save_state({}, tmp_path / "st.json")                                     # rules need resending: ⛔ not sent while the approval is unsettled
    out = tick(store, relay_deps(muse, Phone(sheet_at(9, it)), cards, now=day), tmp_path)
    assert out.get("rules") == "rules_held" and not [r for r, _ in muse.said if r.startswith("idle-rules-")]
    day.t += B.AFTER_ALLOW_WAIT + timedelta(minutes=1)
    tick(store, relay_deps(muse, Phone(sheet_at(9, it)), cards, now=day), tmp_path)
    assert B.Asks.of(store).get(b["id"])["relay"]["state"] == "done"


def test_sheet_seen_again_after_none_goes_to_alex(store, tmp_path):
    # Red if: "none" when about to tap but peek sees it again → the phone is woken repeatedly until attempts run out
    it, a = lamp_ask(store, tmp_path)
    again = {"found": True, "status": "approval", "reply": "Needs approval", "truncated": True}
    phone, cards, muse = Phone("<hierarchy/>"), [], wait_sheet_then(again)
    for _ in range(2):
        tick(store, relay_deps(muse, phone, cards), tmp_path)
    assert len(phone.calls) == 1 and B.Asks.of(store).get(a["id"])["relay"]["state"] == "owner"
    assert any("又看见" in str(c) for k, c in cards if ":approval:" in k)


def test_unknown_click_card_does_not_say_not_clicked(store, tmp_path):
    # Red if: allow with unknown outcome also says "Gideon did not tap for you", and Alex thinks the price is unchanged
    it, a = lamp_ask(store, tmp_path)
    cards = []
    tick(store, relay_deps(wait_sheet_then(), Phone(sheet_at(9, it), [("unknown", {}, "tapped, no readback")]), cards), tmp_path)
    (c,) = [c for k, c in cards if ":approval:" in k]
    assert "可能已点过" in str(c) and "没替你点" not in str(c)
