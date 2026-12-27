# -*- coding: utf-8 -*-
"""Marketplace listing keepalive: daily expiry check -> ask Muse to renew before expiry (persist before asking, new id only on failed, no resend on unknown) ->
renewal counts only when a separate question reads the new expiry; long without interest -> price-drop suggestion (request + market-price card, changed only on owner tap, price read back).
The DB is the throwaway PG from tests/pgtmp.py; Muse (chat / peek), market research and card sending are fake; never touches the phone, Feishu or the network.
Card / reason fragments are Chinese by design (owner-facing text); Muse replies are English."""
from __future__ import annotations

import re

from datetime import datetime, timedelta, timezone

import pytest

from gideon.connectors import musechat as MC
from gideon.dev import backlogdb as BD
from gideon.idle import buyers as B
from gideon.idle import keepalive as K
from gideon.idle import publish as P
from gideon.idle.store import Store

T0 = datetime(2026, 11, 11, 20, 0, tzinfo=timezone.utc)      # local 12:00
TITLE = "Sony WH-1000XM4 headphones"


@pytest.fixture
def store(pgdb):
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    return Store(c.pg("gideon_rw", name))


def listed(store, floor=150, price=200, name="Sony headphones", title=TITLE):
    it = store.add(name=name, floor_cad=floor)
    store.transition(it["id"], "researched", research={"identified": {"brand": "Sony", "model": "WH-1000XM4"},
                                                        "suggestion": {"ok": True, "list_cad": 190, "low_cad": 170,
                                                                       "high_cad": 210, "basis": "旧调研"},
                                                        "comps": [], "at": "2026-11-01T00:00:00+00:00"})
    d = {"title": title, "price_cad": price, "floor_cad": floor,
         "publish": {"final": {"title": title, "price_cad": price}, "sent_at": T0.isoformat()}}
    store.transition(it["id"], "drafted", draft=d)
    store.transition(it["id"], "approved", expect="drafted")
    return store.transition(it["id"], "listed")


def block(ref, state="ACTIVE", expires="2026-11-30", price=200, renew="NO"):
    return f"REF: {ref}\nSTATUS: {state}\nEXPIRES: {expires}\nPRICE: {price}\nRENEW: {renew}"


class Muse:
    """chat picks replies by rid prefix: status (status check) / renew (renewal) / ask (relay); unspecified -> OK."""

    def __init__(self, store=None):
        self.store = store
        self.status, self.renew, self.ask = [], [], []
        self.said = []
        self.on_renew = None

    def chat(self, text, rid):
        self.said.append((rid, text))
        if rid.startswith("idle-renew-") and self.on_renew:
            self.on_renew(rid)
        q = self.status if rid.startswith("idle-ka-") else self.renew if rid.startswith("idle-renew-") else \
            self.ask if rid.startswith("idle-ask-") else []
        st, reply, rs = q.pop(0) if q else ("succeeded", "OK", "done")
        return st, ({"reply": reply, "reply_status": rs} if st == "succeeded" else {}), "msg"

    def peek(self, sent, rid):
        return {"found": False}

    def rids(self, prefix):
        return [r for r, _ in self.said if r.startswith(prefix)]


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t

    def add(self, **kw):
        self.t += timedelta(**kw)


def deps(muse, cards, clock, fail_send=False):
    def send_card(card, key):
        if fail_send:
            raise RuntimeError("feishu down")
        cards.append((key, card))
        return f"om_{len(cards)}"
    return P.Deps(chat=muse.chat, peek=muse.peek, send_card=send_card, now=clock,
                  push_photos=lambda it: pytest.fail("keepalive never pushes photos"))


def run(store, d, tmp_path, market=None):
    return K.tick(store, d, market=market, state_path=tmp_path / "ka.json")


def ka(store, iid):
    return store.get(iid)["draft"].get("keepalive") or {}


# ---------- pure functions ----------

def test_parse_status_only_trusts_asked_refs_and_known_states():
    # Fails if: ref / status words aren't checked, or one missing item still counts as all recognized -> another item's expiry recorded here, or an unchecked item counted as checked
    reply = block("idle-aaaa1111", expires="2026-11-20") + "\n---\n" + block("idle-bbbb2222", state="EXPIRED",
                                                                              expires="UNKNOWN", renew="YES")
    got, ok = K.parse_status(reply, ["idle-aaaa1111", "idle-bbbb2222"])
    assert ok and got["idle-aaaa1111"] == {"state": "ACTIVE", "expires": "2026-11-20", "price": 200.0, "renew": False}
    assert got["idle-bbbb2222"]["state"] == "EXPIRED" and got["idle-bbbb2222"]["expires"] is None and got["idle-bbbb2222"]["renew"]
    got, ok = K.parse_status(block("idle-aaaa1111"), ["idle-aaaa1111", "idle-bbbb2222"])
    assert not ok and list(got) == ["idle-aaaa1111"]                       # asked about two, only one answered
    got, ok = K.parse_status(block("idle-zzzz9999") + "\n" + block("idle-aaaa1111", state="MAYBE"), ["idle-aaaa1111"])
    assert not ok and not got                                              # unasked refs / unrecognized statuses -> not accepted
    assert K.parse_status("I can't see your listings.", ["idle-aaaa1111"]) == ({}, False)
    got, ok = K.parse_status(block("idle-aaaa1111", expires="2026-11-12") + "\n---\n" + block("idle-aaaa1111", expires="2026-12-30"),
                             ["idle-aaaa1111"])
    assert not ok and not got                                              # two blocks for the same item: trust neither
    got, _ = K.parse_status("REF: idle-aaaa1111 STATUS: ACTIVE EXPIRES: 2026-11-20", ["idle-aaaa1111"])
    assert got["idle-aaaa1111"]["renew"] is None                           # unstated RENEW != NO
    assert K.parse_date("**Nov 20, 2026**").isoformat() == "2026-11-20" and K.parse_date("next week") is None


def test_renew_due_and_readback_rules():
    # Fails if: renews when expiry is far / doesn't renew when expired / renews sold items; or read-back trusts "Muse says renewed" without comparing expiry
    today = T0.date()
    assert K.renew_due({"state": "ACTIVE", "expires": "2026-11-13"}, today)
    assert not K.renew_due({"state": "ACTIVE", "expires": "2026-11-20"}, today)
    assert K.renew_due({"state": "EXPIRED", "expires": "2026-11-01"}, today)
    assert K.renew_due({"state": "ACTIVE", "expires": None, "renew": True}, today)
    assert not K.renew_due({"state": "SOLD", "expires": "2026-11-12", "renew": True}, today)
    assert K.renewed({"old_expires": "2026-11-12"}, {"state": "ACTIVE", "expires": "2026-11-19"})
    assert not K.renewed({"old_expires": "2026-11-12"}, {"state": "ACTIVE", "expires": "2026-11-12"})
    assert not K.renewed({"old_expires": None}, {"state": "ACTIVE", "expires": "2026-11-19", "renew": True})
    assert not K.renewed({"old_expires": None}, {"state": "ACTIVE", "expires": "2026-11-19", "renew": None})
    # Marketplace doesn't show expiry; if it was unreadable before renewal -> Renew gone counts as renewed (Fails if: still requiring a readable expiry -> every renewal "not read back")
    assert K.renewed({"old_expires": None, "renew_seen": True}, {"state": "ACTIVE", "expires": None, "renew": False})
    # Renew absent at send time / not recorded in old data (on retry Renew was already gone) -> Renew absence proves nothing
    assert not K.renewed({"old_expires": None, "renew_seen": False}, {"state": "ACTIVE", "expires": None, "renew": False})
    assert not K.renewed({"old_expires": None}, {"state": "ACTIVE", "expires": None, "renew": False})   # old records: still require an expiry
    assert not K.renewed({"old_expires": None}, {"state": "SOLD", "expires": None, "renew": False})
    assert not K.renewed({"old_expires": "2026-11-12"}, {"state": "ACTIVE", "expires": None, "renew": False})
    assert K.renewed({"old_expires": None}, {"state": "ACTIVE", "expires": "2026-11-19", "renew": False})


def test_suggest_price_never_below_floor_and_uses_lower_market():
    # Fails if: not floored -> suggestion below the floor; or market price ignored / suggestion above the current price
    assert K.suggest_price(200, 150, None) == 180
    assert K.suggest_price(200, 150, {"ok": True, "list_cad": 160}) == 160
    assert K.suggest_price(200, 175, {"ok": True, "list_cad": 120}) == 175
    assert K.suggest_price(160, 160, None) is None
    assert K.suggest_price(40, None, {"ok": False}) == 36
    assert K.suggest_price(200, 150.2, {"ok": True, "list_cad": 150.5}) == 151          # decimals aren't truncated below the floor
    it = {"draft": {"price_cad": 200, "keepalive": {"price_cad": 170, "status": {"price": 160}}}}
    assert K.current_price(it) == 160                                       # latest read current price wins (price changed externally)


def test_prompts_pass_muse_gate_and_never_carry_floor(store):
    # Fails if: the prompt includes the floor / non-ASCII / too long -> muse.chat refuses or the floor leaks
    items = [listed(store, floor=123, name=f"x{i}", title=f"Item number {i} " + "y" * 60) for i in range(9)]
    text = K.status_prompt(items)
    no_ids = re.sub(r"idle-[0-9a-z-]+", "", text)                  # item ids are random hex and might happen to contain 123
    assert MC.check_text(text) == text and "123" not in no_ids and text.count("REF idle-") == K.MAX_ITEMS
    assert "read-only" in text and "do not call any tools" not in text     # forbidding tools makes Muse unable to check (observed)
    r = K.renew_prompt(items[0])
    assert MC.check_text(r) == r and "123" not in re.sub(r"idle-[0-9a-z-]+", "", r) and "do not relist" in r


# ---------- status check + renewal + read-back ----------

def test_renew_before_expiry_then_readback_by_separate_check(store, tmp_path):
    # Fails if: no renewal before expiry; or "Muse says renewed" counts as done (no separate read-back question); or renewed again after read-back
    it = listed(store)
    muse, cards, clock = Muse(), [], Clock()
    seen = {}
    muse.on_renew = lambda rid: seen.setdefault("state", ka(store, it["id"])["renew"]["state"])
    muse.status.append(("succeeded", block(it["id"], expires="2026-11-12"), "done"))
    muse.renew.append(("succeeded", "RENEWED: yes EXPIRES: 2026-11-19", "done"))
    out = run(store, deps(muse, cards, clock), tmp_path)
    assert seen["state"] == "sent"                                         # persisted before asking Muse
    r = ka(store, it["id"])["renew"]
    assert out[f"renew:{it['id']}"] == "renew_claimed" and r["state"] == "claimed" and r["old_expires"] == "2026-11-12"
    clock.add(minutes=30)
    run(store, deps(muse, cards, clock), tmp_path)
    assert len(muse.rids("idle-ka-")) == 1                                 # no new question before VERIFY_GAP
    clock.add(minutes=40)
    muse.status.append(("succeeded", block(it["id"], expires="2026-11-19"), "done"))
    out = run(store, deps(muse, cards, clock), tmp_path)
    r = ka(store, it["id"])["renew"]
    assert "renew_verified" in out["status"] and r["state"] == "done" and r["new_expires"] == "2026-11-19"
    assert len(muse.rids("idle-renew-")) == 1 and not [c for k, c in cards if "renewfail" in k]


def test_renew_not_readback_tells_alex_and_never_renews_same_period_again(store, tmp_path):
    # Fails if: unchanged expiry counts as renewed; or the owner isn't told after VERIFY_MAX; or the same period is renewed repeatedly
    it = listed(store)
    muse, cards, clock = Muse(), [], Clock()
    muse.status.append(("succeeded", block(it["id"], expires="2026-11-12"), "done"))
    run(store, deps(muse, cards, clock), tmp_path)
    for _ in range(3):
        clock.add(days=1)                                                  # checked once a day at the same (daytime) moment
        muse.status.append(("succeeded", block(it["id"], expires="2026-11-12"), "done"))
        run(store, deps(muse, cards, clock), tmp_path)
    r = ka(store, it["id"])["renew"]
    assert r["state"] == "failed" and any("续期没读回" in str(c) for k, c in cards)
    assert len(muse.rids("idle-renew-")) == 1


def test_renew_failed_retries_with_new_rid_then_tells_alex(store, tmp_path):
    # Fails if: failed doesn't get a new request_id (executor replays the old failure) / infinite retries / owner not told at the limit
    it = listed(store)
    muse, cards, clock = Muse(), [], Clock()
    muse.status.append(("succeeded", block(it["id"], expires="2026-11-12"), "done"))
    muse.renew += [("failed", "", "")] * 5
    for _ in range(5):
        run(store, deps(muse, cards, clock), tmp_path)
        clock.add(minutes=15)
    rids = muse.rids("idle-renew-")
    assert len(rids) == K.RENEW_TRIES == len(set(rids))
    assert ka(store, it["id"])["renew"]["state"] == "failed" and any("续期失败" in str(c) for _, c in cards)


def test_renew_unknown_or_crash_never_resends(store, tmp_path):
    # Fails if: unknown / a crash after sent asks again -> possible duplicate action on the listing
    it = listed(store)
    muse, cards, clock = Muse(), [], Clock()
    muse.status.append(("succeeded", block(it["id"], expires="2026-11-12"), "done"))
    muse.renew.append(("unknown", "", ""))
    run(store, deps(muse, cards, clock), tmp_path)
    clock.add(minutes=15)
    run(store, deps(muse, cards, clock), tmp_path)
    assert len(muse.rids("idle-renew-")) == 1 and ka(store, it["id"])["renew"]["state"] == "unknown"
    assert any("续期结果不明" in str(c) for _, c in cards)
    it2 = listed(store, name="Lamp", title="Desk lamp")
    cur = store.get(it2["id"])
    store.transition(it2["id"], "listed", expect_rev=cur["rev"], draft={**cur["draft"], "keepalive": {
        "status": {"state": "ACTIVE", "expires": "2026-11-12", "at": clock().isoformat()},
        "renew": {"state": "sent", "rid": "idle-renew-x", "at": clock().isoformat(), "for": "2026-11-12"}}})
    muse2 = Muse()
    run(store, deps(muse2, cards, clock), tmp_path)
    assert not muse2.rids("idle-renew-") and ka(store, it2["id"])["renew"]["state"] == "unknown"


def test_muse_cannot_renew_tells_alex(store, tmp_path):
    # Fails if: Muse saying CANNOT is recorded as claimed -> owner told only two days later, listing may already have expired
    it = listed(store)
    muse, cards = Muse(), []
    muse.status.append(("succeeded", block(it["id"], state="EXPIRED", expires="2026-11-10", renew="YES"), "done"))
    muse.renew.append(("succeeded", "CANNOT: Renew is not available for this listing", "done"))
    run(store, deps(muse, cards, Clock()), tmp_path)
    assert ka(store, it["id"])["renew"]["state"] == "failed"
    assert any("续期失败" in str(c) and "Renew is not available" in str(c) for _, c in cards)


def test_quiet_hours_and_far_expiry_do_not_touch_phone(store, tmp_path):
    # Fails if: the phone is woken at night / renewal when expiry is far / several questions a day
    it = listed(store)
    muse, cards = Muse(), []
    night = Clock(datetime(2026, 11, 11, 8, 0, tzinfo=timezone.utc))          # local 00:00
    run(store, deps(muse, cards, night), tmp_path)
    assert not muse.said
    clock = Clock()
    muse.status.append(("succeeded", block(it["id"], expires="2026-11-25"), "done"))
    run(store, deps(muse, cards, clock), tmp_path)
    clock.add(hours=3)
    run(store, deps(muse, cards, clock), tmp_path)
    assert len(muse.rids("idle-ka-")) == 1 and not muse.rids("idle-renew-")
    assert ka(store, it["id"])["status"]["expires"] == "2026-11-25"


def test_unparsed_status_goes_to_alex_once_and_no_renew(store, tmp_path):
    # Fails if: unrecognized replies still trigger guessed renewals; or raw text is pushed every round
    it = listed(store)
    muse, cards, clock = Muse(), [], Clock()
    muse.status += [("succeeded", "Sorry, Marketplace isn't connected.", "done")] * 2
    run(store, deps(muse, cards, clock), tmp_path)
    clock.add(hours=2)
    run(store, deps(muse, cards, clock), tmp_path)
    assert len(muse.rids("idle-ka-")) == 2 and not muse.rids("idle-renew-")
    assert len([k for k, _ in cards if ":raw:" in k]) == 1


def test_more_than_eight_listed_are_checked_oldest_first(store, tmp_path):
    # Fails if: only the first 8 are asked -> the 9th item's expiry is never checked
    items = [listed(store, name=f"x{i}", title=f"Item {i}") for i in range(9)]
    muse, cards, clock = Muse(), [], Clock()
    muse.status.append(("succeeded", "\n---\n".join(block(it["id"]) for it in items[:8]), "done"))
    run(store, deps(muse, cards, clock), tmp_path)
    clock.add(hours=1, minutes=5)
    muse.status.append(("succeeded", block(items[8]["id"]), "done"))
    run(store, deps(muse, cards, clock), tmp_path)
    assert items[8]["id"] in muse.said[-1][1] and ka(store, items[8]["id"])["status"]["state"] == "ACTIVE"


def test_card_send_failure_is_kept_and_resent(store, tmp_path):
    # Fails if: an unsent card is dropped -> the owner never learns the renewal failed
    it = listed(store)
    muse, cards, clock = Muse(), [], Clock()
    muse.status.append(("succeeded", block(it["id"], expires="2026-11-12"), "done"))
    muse.renew.append(("succeeded", "CANNOT: no", "done"))
    run(store, deps(muse, cards, clock, fail_send=True), tmp_path)
    assert ka(store, it["id"])["notices"]
    run(store, deps(muse, cards, clock), tmp_path)
    assert any("续期失败" in str(c) for _, c in cards) and not ka(store, it["id"])["notices"]


# ---------- long without interest: price-drop suggestion ----------

def market_ok(it):
    return {"suggestion": {"ok": True, "list_cad": 170, "low_cad": 160, "high_cad": 185, "basis": "3 条在售"},
            "comps": [{"url": "https://www.kijiji.ca/v/1", "title": "XM4", "price_cad": 175.0, "source": "kijiji"}],
            "at": "2026-11-19T20:00:00+00:00"}


def _stale_setup(store, tmp_path, floor=150, price=200):
    it = listed(store, floor=floor, price=price)
    muse, cards, clock = Muse(), [], Clock()
    muse.status.append(("succeeded", block(it["id"], expires="2026-12-30", price=price), "done"))
    run(store, deps(muse, cards, clock), tmp_path, market=market_ok)
    clock.add(days=8)
    muse.status.append(("succeeded", block(it["id"], expires="2026-12-30", price=price), "done"))
    return it, muse, cards, clock


def test_stale_listing_gets_price_card_with_market_and_only_changes_on_click(store, tmp_path):
    # Fails if: no suggestion without interest; or the card lacks the market price; or Muse is asked to change the price without a tap; or the price isn't read back after approval
    it, muse, cards, clock = _stale_setup(store, tmp_path)
    out = run(store, deps(muse, cards, clock), tmp_path, market=market_ok)
    assert out[f"stale:{it['id']}"] == "suggest:200->170"
    sg = ka(store, it["id"])["suggest"]
    a = B.Asks.of(store).get(sg["ask"])
    assert a["kind"] == K.KIND and float(a["amount_cad"]) == 170 and a["status"] == "pending" and a["card_mid"]
    card = str([c for k, c in cards if k == B.card_key(a)][0])
    assert "C$170" in card and "kijiji" in card and "底价 C$150" in card and "ask_yes" in card
    B.tick(store, deps(muse, cards, clock), state_path=tmp_path / "b.json")
    assert not muse.rids("idle-ask-")                                    # no relay without a tap
    B.handle_action(store, {"idle": it["id"], "act": "ask_yes", "ask": a["id"], "st": "pending"}, is_owner=True)
    B.save_state({"rules": B.rules_version(B.buyer_rules()), "last_try": clock().isoformat()}, tmp_path / "b.json")
    B.tick(store, deps(muse, cards, clock), state_path=tmp_path / "b.json")
    relay = [t for r, t in muse.said if r.startswith("idle-ask-")]
    # the old price is matched as a whole number: random item / order ids containing "150" (e.g. idle-de251503) ⛔ false red
    assert len(relay) == 1 and "changed to 170 CAD" in relay[0] and not re.search(r"\b150\b", relay[0])
    run(store, deps(muse, cards, clock), tmp_path, market=market_ok)
    assert ka(store, it["id"])["suggest"]["state"] == "approved"
    clock.add(hours=2)
    muse.status.append(("succeeded", block(it["id"], expires="2026-12-30", price=170), "done"))
    out = run(store, deps(muse, cards, clock), tmp_path, market=market_ok)
    k = ka(store, it["id"])
    assert "price_verified" in out["status"] and k["suggest"]["state"] == "done" and k["price_cad"] == 170
    assert K.current_price(store.get(it["id"])) == 170


def test_decline_suggestion_does_not_bother_muse_and_waits_stale_days(store, tmp_path):
    # Fails if: an owner decline still tells Muse to "turn down the buyer" (there is no buyer); or a new suggestion comes the next day
    it, muse, cards, clock = _stale_setup(store, tmp_path)
    run(store, deps(muse, cards, clock), tmp_path, market=market_ok)
    a = B.Asks.of(store).get(ka(store, it["id"])["suggest"]["ask"])
    resp, c = B.handle_action(store, {"idle": it["id"], "act": "ask_no", "ask": a["id"], "st": "pending"}, is_owner=True)
    assert "不打扰 Muse" in str(resp) and "转告" not in str(resp) and "不打扰 Muse" in str(c)
    B.save_state({"rules": B.rules_version(B.buyer_rules()), "last_try": clock().isoformat()}, tmp_path / "b.json")
    B.tick(store, deps(muse, cards, clock), state_path=tmp_path / "b.json")
    assert not muse.rids("idle-ask-") and B.Asks.of(store).get(a["id"])["relay"]["state"] == "skipped"
    clock.add(days=1)
    run(store, deps(muse, cards, clock), tmp_path, market=market_ok)
    assert ka(store, it["id"])["suggest"]["state"] == "declined" and len(B.Asks.of(store).list()) == 1


def test_buyer_activity_blocks_suggestion(store, tmp_path):
    # Fails if: buyer conversations / Muse's confirmation requests are ignored -> a price drop is suggested while people are asking
    it, muse, cards, clock = _stale_setup(store, tmp_path)
    B.Asks.of(store).add_convos([{"sig": "s1", "item_id": it["id"], "item": TITLE, "buyer": "Sam", "said": "still there?"}],
                                "rq")
    store.pg.run(f"UPDATE gideon.idle_convo SET seen = '{(clock() - timedelta(days=2)).isoformat()}' WHERE sig = 's1';")
    run(store, deps(muse, cards, clock), tmp_path, market=market_ok)
    assert not (ka(store, it["id"]).get("suggest") or {}).get("ask")


def test_at_floor_tells_once_without_ask_and_market_failure_falls_back(store, tmp_path):
    # Fails if: at the floor a below-floor request is still created; or a failed re-research means no suggestion / the card doesn't say the old research was used
    it, muse, cards, clock = _stale_setup(store, tmp_path, floor=200, price=200)

    def broken(it):
        raise RuntimeError("searx down")
    out = run(store, deps(muse, cards, clock), tmp_path, market=broken)
    assert out[f"stale:{it['id']}"] == "at_floor" and not B.Asks.of(store).list()
    c = str([c for k, c in cards if ":floor:" in k][0])
    assert "沿用上架前调研" in c and "searx down" in c
    clock.add(days=1)
    run(store, deps(muse, cards, clock), tmp_path, market=broken)
    assert len([k for k, _ in cards if ":floor:" in k]) == 1


def test_price_readback_times_out_even_when_price_never_read(store, tmp_path):
    # Fails if: after a price change the status never includes PRICE -> stuck in approved forever, owner not reminded
    it, muse, cards, clock = _stale_setup(store, tmp_path)
    run(store, deps(muse, cards, clock), tmp_path, market=market_ok)
    a = B.Asks.of(store).get(ka(store, it["id"])["suggest"]["ask"])
    B.handle_action(store, {"idle": it["id"], "act": "ask_yes", "ask": a["id"], "st": "pending"}, is_owner=True)
    B.save_state({"rules": B.rules_version(B.buyer_rules()), "last_try": clock().isoformat()}, tmp_path / "b.json")
    B.tick(store, deps(muse, cards, clock), state_path=tmp_path / "b.json")
    run(store, deps(muse, cards, clock), tmp_path, market=market_ok)
    for _ in range(3):
        clock.add(days=1)
        muse.status.append(("succeeded", "REF: %s STATUS: ACTIVE EXPIRES: 2026-12-30 RENEW: NO" % it["id"], "done"))
        run(store, deps(muse, cards, clock), tmp_path, market=market_ok)
    assert ka(store, it["id"])["suggest"]["state"] == "unverified" and any("改价没读回" in str(c) for _, c in cards)


def test_readback_times_out_even_when_muse_never_answers(store, tmp_path):
    # Fails if: after renewal Muse never replies / replies unrecognizably -> stuck in claimed forever, owner unaware
    it = listed(store)
    muse, cards, clock = Muse(), [], Clock()
    muse.status.append(("succeeded", block(it["id"], expires="2026-11-12"), "done"))
    run(store, deps(muse, cards, clock), tmp_path)
    for _ in range(3):
        clock.add(days=1)
        muse.status.append(("succeeded", "Sorry, I can't open Marketplace now.", "done"))
        run(store, deps(muse, cards, clock), tmp_path)
    assert ka(store, it["id"])["renew"]["state"] == "failed" and any("续期没读回" in str(c) for _, c in cards)


def test_no_suggestion_when_marketplace_says_sold_and_orphan_ask_is_adopted(store, tmp_path):
    # Fails if: a price drop is suggested although Muse says sold; or a request created but not recorded on the item leads to a second one next round
    it, muse, cards, clock = _stale_setup(store, tmp_path)
    muse.status[-1] = ("succeeded", block(it["id"], state="SOLD", expires="2026-12-30"), "done")
    run(store, deps(muse, cards, clock), tmp_path, market=market_ok)
    assert not B.Asks.of(store).list()
    it2 = listed(store, name="Lamp", title="Desk lamp")
    cur = store.get(it2["id"])
    store.transition(it2["id"], "listed", expect_rev=cur["rev"], draft={**cur["draft"], "keepalive": {
        "since": (clock() - timedelta(days=9)).isoformat(),
        "status": {"state": "ACTIVE", "expires": "2026-12-30", "price": 200, "at": clock().isoformat()}}})
    orphan, _ = B.ask(store, store.get(it2["id"]), kind=K.KIND, amount=175, summary="Gideon suggests 175")
    out = run(store, deps(muse, cards, clock), tmp_path, market=market_ok)
    assert out[f"stale:{it2['id']}"] == "suggest:200->175" and ka(store, it2["id"])["suggest"]["ask"] == orphan["id"]
    assert len(B.Asks.of(store).list(f"t.item_id = '{it2['id']}'")) == 1


# ---------- review regressions (round 3, full re-review) ----------

def _set_ka(store, iid, **kw):
    cur = store.get(iid)
    return store.transition(iid, "listed", expect_rev=cur["rev"],
                            draft={**cur["draft"], "keepalive": {**(cur["draft"].get("keepalive") or {}), **kw}})


def test_noexp_renew_waits_cooldown_not_forever(store, tmp_path):
    # Fails if: with unreadable expiry, for is fixed to noexp -> after one renewal it never renews again
    it = listed(store)
    clock = Clock()
    _set_ka(store, it["id"], renew={"state": "failed", "for": "noexp", "at": (clock() - timedelta(days=1)).isoformat()})
    muse, cards = Muse(), []
    muse.status.append(("succeeded", block(it["id"], expires="UNKNOWN", renew="YES"), "done"))
    run(store, deps(muse, cards, clock), tmp_path)
    assert not muse.rids("idle-renew-")                                    # no request within the cooldown
    _set_ka(store, it["id"], renew={"state": "failed", "for": "noexp", "at": (clock() - timedelta(days=4)).isoformat()})
    run(store, deps(muse, cards, clock), tmp_path)
    assert len(muse.rids("idle-renew-")) == 1                              # after the cooldown Marketplace offers Renew again: renew again


@pytest.mark.parametrize("rn", [
    {"state": "unknown", "reason": "叫 Muse 续期的消息结果不明(unknown:x)"},
    {"state": "failed", "unverified": True, "reason": "续期后一直没读到新的到期日"},
    {"state": "failed", "reason": "续期后读回的到期日仍是 读不到"},             # old data has no unverified key
], ids=["unknown", "timeout", "legacy-unverified"])
def test_noexp_ambiguous_renew_not_resent_after_cooldown(store, tmp_path, rn):
    # Fails if: with unreadable expiry, an unknown / read-back-timeout renewal is requested again after the 3-day cooldown (the last one may have succeeded / be awaiting approval)
    it = listed(store)
    clock = Clock()
    _set_ka(store, it["id"], renew={**rn, "for": "noexp", "rid": "idle-renew-old", "at": (clock() - timedelta(days=10)).isoformat()})
    muse, cards = Muse(), []
    muse.status.append(("succeeded", block(it["id"], expires="UNKNOWN", renew="YES"), "done"))
    run(store, deps(muse, cards, clock), tmp_path)
    assert not muse.rids("idle-renew-") and ka(store, it["id"])["renew"]["state"] == rn["state"]
    # That period's expiry was unreadable: a later date read may just be the original expiry (last one still awaiting approval), proving no new period -> still no request
    clock.add(days=1)
    muse.status.append(("succeeded", block(it["id"], expires="2026-11-13"), "done"))
    run(store, deps(muse, cards, clock), tmp_path)
    assert not muse.rids("idle-renew-")


def test_dated_ambiguous_renew_needs_new_date(store, tmp_path):
    # Fails if: with expiry X readable before renewal and an unknown outcome, after the cooldown an unreadable expiry / a date earlier than X triggers a request; or a new expiry later than X still doesn't release
    it = listed(store)
    clock = Clock()
    _set_ka(store, it["id"], renew={"state": "unknown", "for": "2026-11-05", "rid": "idle-renew-old",
                                    "at": (clock() - timedelta(days=5)).isoformat()})
    muse, cards = Muse(), []
    muse.status.append(("succeeded", block(it["id"], expires="UNKNOWN", renew="YES"), "done"))
    run(store, deps(muse, cards, clock), tmp_path)
    assert not muse.rids("idle-renew-")
    clock.add(days=1)                                                      # a date earlier than that period's: not a new period
    muse.status.append(("succeeded", block(it["id"], expires="2026-11-01", renew="YES"), "done"))
    run(store, deps(muse, cards, clock), tmp_path)
    assert not muse.rids("idle-renew-")
    clock.add(days=1)
    muse.status.append(("succeeded", block(it["id"], expires="2026-11-13"), "done"))
    run(store, deps(muse, cards, clock), tmp_path)
    assert len(muse.rids("idle-renew-")) == 1 and ka(store, it["id"])["renew"]["for"] == "2026-11-13"


def test_alex_release_lets_ambiguous_renew_go_once(store, tmp_path):
    # Fails if: after the owner confirms the renewal failed it never renews; or the release also applies to non-unknown states / the release marker isn't cleared by the next renewal
    it = listed(store)
    clock = Clock()
    _set_ka(store, it["id"], renew={"state": "unknown", "for": "noexp", "rid": "idle-renew-old",
                                    "at": (clock() - timedelta(hours=5)).isoformat()})
    rn = K.release_renew(store, it["id"], now=clock())
    assert rn["released_at"] == clock().isoformat() and rn["state"] == "unknown"     # read back
    muse, cards = Muse(), []
    muse.status.append(("succeeded", block(it["id"], expires="UNKNOWN", renew="YES"), "done"))
    run(store, deps(muse, cards, clock), tmp_path)
    r = ka(store, it["id"])["renew"]
    assert len(muse.rids("idle-renew-")) == 1 and "released_at" not in r            # a release is used once
    assert muse.rids("idle-renew-")[0] != f"idle-renew-{it['id']}-noexp-0"          # differs from the previous round's rid, so the executor doesn't replay
    _set_ka(store, it["id"], renew={"state": "done", "for": "noexp", "at": clock().isoformat()})
    with pytest.raises(ValueError):
        K.release_renew(store, it["id"], now=clock())


def test_same_period_rerenew_uses_fresh_request_id(store, tmp_path):
    # Fails if: renewing the same period again (after cooldown / release) still uses rid idle-renew-<id>-<period>-0 -> the executor replays the last receipt without sending
    it = listed(store)
    clock = Clock()
    muse, cards = Muse(), []
    for _ in range(2):                                                     # modify the previous round's record (keeping round and other fields)
        _set_ka(store, it["id"], renew={**(ka(store, it["id"]).get("renew") or {}), "state": "failed", "for": "noexp",
                                        "reason": "连续 3 次没发出去:x", "at": (clock() - timedelta(days=4)).isoformat()})
        muse.status.append(("succeeded", block(it["id"], expires="UNKNOWN", renew="YES"), "done"))
        run(store, deps(muse, cards, clock), tmp_path)
        clock.add(days=1)
    rids = muse.rids("idle-renew-")
    assert len(rids) == 2 and len(set(rids)) == 2
    # Renewing again within the same second (frozen clock) doesn't collide either: rounds increment, not clock-based
    _set_ka(store, it["id"], renew={**ka(store, it["id"])["renew"], "state": "unknown", "released_at": clock().isoformat()})
    muse.status.append(("succeeded", block(it["id"], expires="UNKNOWN", renew="YES"), "done"))
    run(store, deps(muse, cards, clock), tmp_path)
    rids = muse.rids("idle-renew-")
    assert len(rids) == 3 and len(set(rids)) == 3


def test_definite_noexp_failure_still_uses_cooldown(store, tmp_path):
    # Fails if: explicit executor failures (not sent) are also blocked forever like unknown -> listings with unreadable expiry never renew again
    it = listed(store)
    clock = Clock()
    _set_ka(store, it["id"], renew={"state": "failed", "for": "noexp", "reason": "连续 3 次没发出去:x",
                                    "at": (clock() - timedelta(days=4)).isoformat()})
    muse, cards = Muse(), []
    muse.status.append(("succeeded", block(it["id"], expires="UNKNOWN", renew="YES"), "done"))
    run(store, deps(muse, cards, clock), tmp_path)
    assert len(muse.rids("idle-renew-")) == 1


def test_readback_timeout_marks_unverified(store, tmp_path):
    # Fails if: read-back-timeout failed lacks unverified -> after cooldown it's treated as a plain failure and resent
    it = listed(store)
    clock = Clock()
    _set_ka(store, it["id"], renew={"state": "claimed", "for": "noexp", "rid": "idle-renew-old",
                                    "at": (clock() - timedelta(days=3)).isoformat()},
            status={"state": "ACTIVE", "expires": None, "at": clock().isoformat()})
    muse, cards = Muse(), []
    muse.status.append(("succeeded", block(it["id"], expires="UNKNOWN", renew="YES"), "done"))
    run(store, deps(muse, cards, clock), tmp_path)
    r = ka(store, it["id"])["renew"]
    assert r["state"] == "failed" and r.get("unverified") is True


def test_failed_renew_retry_is_cancelled_when_listing_sold(store, tmp_path):
    # Fails if: failed moving to todo ignores the latest status -> Muse asked to renew an item already sold
    it = listed(store)
    muse, cards, clock = Muse(), [], Clock()
    muse.status.append(("succeeded", block(it["id"], expires="2026-11-12"), "done"))
    muse.renew.append(("failed", "", ""))
    run(store, deps(muse, cards, clock), tmp_path)
    assert ka(store, it["id"])["renew"]["state"] == "todo"
    clock.add(hours=1, minutes=5)
    _set_ka(store, it["id"], status={**ka(store, it["id"])["status"], "state": "SOLD", "at": clock().isoformat()})
    out = run(store, deps(muse, cards, clock), tmp_path)
    assert out[f"renew:{it['id']}"] == "renew_cancelled" and len(muse.rids("idle-renew-")) == 1


def test_stale_status_blocks_suggestion(store, tmp_path):
    # Fails if: status checks keep failing and a price drop is still suggested based on a "live" status from days ago
    it, muse, cards, clock = _stale_setup(store, tmp_path)
    muse.status[-1] = ("failed", "", "")
    clock.add(days=2)
    run(store, deps(muse, cards, clock), tmp_path, market=market_ok)
    assert not B.Asks.of(store).list()


def test_approved_orphan_ask_is_adopted_not_duplicated(store, tmp_path):
    # Fails if: an orphan request already approved by the owner isn't recovered (only pending is) -> a second request, possibly two price drops
    it, muse, cards, clock = _stale_setup(store, tmp_path)
    orphan, _ = B.ask(store, store.get(it["id"]), kind=K.KIND, amount=175, summary="Gideon suggests 175")
    B.handle_action(store, {"idle": it["id"], "act": "ask_yes", "ask": orphan["id"], "st": "pending"}, is_owner=True)
    run(store, deps(muse, cards, clock), tmp_path, market=market_ok)
    assert ka(store, it["id"])["suggest"]["ask"] == orphan["id"] and len(B.Asks.of(store).list()) == 1


def test_decline_cooldown_counts_from_decision(store, tmp_path):
    # Fails if: the wait after a decline counts from the suggestion time -> declined after 8 days, suggested again next round
    it, muse, cards, clock = _stale_setup(store, tmp_path)
    run(store, deps(muse, cards, clock), tmp_path, market=market_ok)
    a = B.Asks.of(store).get(ka(store, it["id"])["suggest"]["ask"])
    clock.add(days=8)
    B.handle_action(store, {"idle": it["id"], "act": "ask_no", "ask": a["id"], "st": "pending"}, is_owner=True)
    B.Asks.of(store).update(B.Asks.of(store).get(a["id"]), relay={"state": "skipped"})
    muse.status.append(("succeeded", block(it["id"], expires="2026-12-30"), "done"))
    run(store, deps(muse, cards, clock), tmp_path, market=market_ok)
    clock.add(days=1)
    muse.status.append(("succeeded", block(it["id"], expires="2026-12-30"), "done"))
    run(store, deps(muse, cards, clock), tmp_path, market=market_ok)
    assert ka(store, it["id"])["suggest"]["state"] == "declined" and len(B.Asks.of(store).list()) == 1


def test_unsent_suggest_card_is_resent_with_market_not_generic(store, tmp_path):
    # Fails if: an unsent price-drop card is resent by buyers as a generic confirmation card -> the market price is lost
    it, muse, cards, clock = _stale_setup(store, tmp_path)
    run(store, deps(muse, cards, clock, fail_send=True), tmp_path, market=market_ok)
    a = B.Asks.of(store).get(ka(store, it["id"])["suggest"]["ask"])
    assert not a["card_mid"]
    store.pg.run(f"UPDATE gideon.idle_ask SET created = now() - interval '5 minutes' WHERE id = '{a['id']}';")  # past the resend threshold
    B.save_state({"rules": B.rules_version(B.buyer_rules()), "last_try": clock().isoformat()}, tmp_path / "b.json")
    B.tick(store, deps(muse, cards, clock), state_path=tmp_path / "b.json")
    assert not [k for k, _ in cards if k == B.card_key(a)]                 # buyers doesn't send the generic card
    run(store, deps(muse, cards, clock), tmp_path, market=market_ok)
    sent = [c for k, c in cards if k == B.card_key(a)]
    assert len(sent) == 1 and "kijiji" in str(sent[0]) and B.Asks.of(store).get(a["id"])["card_mid"]


# ---------- Gideon verifies and taps approval sheets itself ----------

class Approver:
    def __init__(self, *outs):
        self.outs, self.calls = list(outs), []

    def __call__(self, expect, rid):
        self.calls.append((rid, dict(expect)))
        return self.outs.pop(0)


def decided(d, *reasons):
    return "succeeded", {"decision": d, "reasons": list(reasons)}, ""


def test_read_only_status_approval_is_allowed_by_gideon(store, tmp_path):
    # Fails if: a read-only status check needing approval still sends the owner a card to tap on the phone; verification isn't read-only (kind=read)
    it = listed(store)
    muse, cards, clock = Muse(), [], Clock()
    muse.status.append(("succeeded", "", "approval"))
    ap = Approver(decided("allow"))
    d = deps(muse, cards, clock)
    d.approve = ap
    out = run(store, d, tmp_path)
    assert "approve_allow" in out["status"] and not cards
    assert ap.calls[0][1] == {"kind": "read"} and ap.calls[0][0].startswith("idle-ka-")


def test_status_approval_not_recognized_asks_alex_once(store, tmp_path):
    # Fails if: unrecognized / write-action sheets are tapped; or the owner isn't told; the card still says "won't tap for you"
    listed(store)
    muse, cards, clock = Muse(), [], Clock()
    muse.status.append(("succeeded", "", "approval"))
    d = deps(muse, cards, clock)
    d.approve = Approver(decided("skip", "审批单是写动作(create),不是 Gideon 叫的只读查询"))
    run(store, d, tmp_path)
    assert len(cards) == 1 and "写动作" in str(cards[0][1]) and "不替你点" not in str(cards[0][1])


def test_renew_approval_checked_against_listed_item(store, tmp_path):
    # Fails if: renewal sheets are tapped unverified / verified against a title or price not from the registered item / a card is sent although allowed
    it = listed(store)
    muse, cards, clock = Muse(), [], Clock()
    muse.status.append(("succeeded", block(it["id"], expires="2026-11-12"), "done"))
    muse.renew.append(("succeeded", "", "approval"))
    ap = Approver(decided("allow"))
    d = deps(muse, cards, clock)
    d.approve = ap
    run(store, d, tmp_path)
    assert ap.calls[0][1] == {"kind": "renew", "ref": it["id"], "title": TITLE, "price": "200"}   # the test item has no listing link
    assert ka(store, it["id"])["renew"]["state"] == "claimed" and not cards


def test_renew_approval_mismatch_is_denied_and_alex_told(store, tmp_path):
    # Fails if: mismatched renewal sheets are tapped / a deny is treated as renewed (claimed) / the owner isn't told
    it = listed(store)
    muse, cards, clock = Muse(), [], Clock()
    muse.status.append(("succeeded", block(it["id"], expires="2026-11-12"), "done"))
    muse.renew.append(("succeeded", "", "approval"))
    d = deps(muse, cards, clock)
    d.approve = Approver(decided("deny", "标题:审批单「Other」≠ 定稿"))
    run(store, d, tmp_path)
    r = ka(store, it["id"])["renew"]
    assert r["state"] == "failed" and "拒绝" in r["reason"]
    assert any("续期失败" in str(c) and "Other" in str(c) for _, c in cards)


def test_renew_approval_failed_click_asks_alex(store, tmp_path):
    # Fails if: a failed tap (phone busy / not enabled) silently waits two days
    it = listed(store)
    muse, cards, clock = Muse(), [], Clock()
    muse.status.append(("succeeded", block(it["id"], expires="2026-11-12"), "done"))
    muse.renew.append(("succeeded", "", "approval"))
    d = deps(muse, cards, clock)
    d.approve = Approver(("rejected", {}, "muse.approve 已实现但未验收启用"))
    run(store, d, tmp_path)
    assert ka(store, it["id"])["renew"]["state"] == "claimed"
    assert any("续期的审批要你看一眼" in str(c) and "未验收启用" in str(c) for _, c in cards)


def test_renew_expect_carries_listing_link():
    # Fails if: renewal verification lacks this listing's link, so a sheet for another listing passes
    it = {"id": "idle-aaaa1111", "draft": {"publish": {"final": {"title": TITLE}, "listing": {"url": "https://f.b/1"}}}}
    assert K.renew_expect(it, {"price": 200}) == {"kind": "renew", "ref": "idle-aaaa1111", "title": TITLE, "price": "200",
                                                  "link": "https://f.b/1"}



def test_late_renew_approval_is_checked_in_later_rounds(store, tmp_path):
    # Fails if: the renewal message didn't finish that round and the sheet appears later -> later rounds skip claimed and nobody taps or reminds
    it = listed(store)
    muse, cards, clock = Muse(), [], Clock()
    muse.status.append(("succeeded", block(it["id"], expires="2026-11-12"), "done"))
    muse.renew.append(("succeeded", "", "streaming"))
    ap = Approver(decided("none"), decided("allow"))
    d = deps(muse, cards, clock)
    d.approve = ap
    run(store, d, tmp_path)
    assert ka(store, it["id"])["renew"]["state"] == "claimed" and not ap.calls
    clock.add(minutes=10)
    out = run(store, d, tmp_path)
    assert out[f"renew:{it['id']}"] == "renew_late_none"
    clock.add(minutes=10)
    out = run(store, d, tmp_path)
    assert out[f"renew:{it['id']}"] == "renew_late_allow" and not cards
    assert ap.calls[0][0] != ap.calls[1][0] and ap.calls[1][1]["kind"] == "renew"
    clock.add(minutes=10)
    run(store, d, tmp_path)
    assert len(ap.calls) == 2                       # once handled, no further looks


# ---------- unreadable expiry is normal; don't disturb the owner ----------

def _daily(store, muse, cards, clock, tmp_path, it, days, **kw):
    for _ in range(days):
        clock.add(days=1)
        muse.status.append(("succeeded", block(it["id"], **kw), "done"))
        run(store, deps(muse, cards, clock), tmp_path)


def test_active_unknown_expiry_no_renew_is_normal_until_two_weeks(store, tmp_path):
    # Fails if: right after listing, Muse's ACTIVE / EXPIRES UNKNOWN / RENEW NO triggers a card "check Your listings occasionally";
    # or ~14 days of this says nothing / says it daily / omits the number of days
    it = listed(store)
    muse, cards, clock = Muse(), [], Clock()
    muse.status.append(("succeeded", block(it["id"], expires="UNKNOWN", renew="NO"), "done"))
    run(store, deps(muse, cards, clock), tmp_path)
    _daily(store, muse, cards, clock, tmp_path, it, K.NOEXP_ALERT_DAYS - 1, expires="UNKNOWN", renew="NO")
    assert not cards and not muse.rids("idle-renew-")                      # 13 days: normal; no card, no renewal
    assert len(muse.rids("idle-ka-")) == K.NOEXP_ALERT_DAYS                # still one read-only check per day
    _daily(store, muse, cards, clock, tmp_path, it, 1, expires="UNKNOWN", renew="NO")
    assert len(cards) == 1
    body = str(cards[0][1])
    assert f"{K.NOEXP_ALERT_DAYS} 天" in body and "Renew" in body and "偶尔" not in body
    _daily(store, muse, cards, clock, tmp_path, it, 5, expires="UNKNOWN", renew="NO")
    assert len(cards) == 1                                                 # said only once


def test_noexp_renew_yes_renews_itself_and_reads_back_by_renew_gone(store, tmp_path):
    # Fails if: RENEW YES doesn't trigger a renewal; or read-back after renewal still requires a readable expiry -> red "renewal not read back" card after 48 hours; or the two-week timer doesn't restart after renewal
    it = listed(store)
    muse, cards, clock = Muse(), [], Clock()
    muse.status.append(("succeeded", block(it["id"], expires="UNKNOWN", renew="NO"), "done"))
    run(store, deps(muse, cards, clock), tmp_path)
    _daily(store, muse, cards, clock, tmp_path, it, 6, expires="UNKNOWN", renew="NO")
    muse.renew.append(("succeeded", "RENEWED: yes EXPIRES: UNKNOWN", "done"))
    _daily(store, muse, cards, clock, tmp_path, it, 1, expires="UNKNOWN", renew="YES")
    assert len(muse.rids("idle-renew-")) == 1 and ka(store, it["id"])["renew"]["state"] == "claimed"
    clock.add(hours=1, minutes=5)                                          # a separate read-back question after VERIFY_GAP
    muse.status.append(("succeeded", block(it["id"], expires="UNKNOWN", renew="NO"), "done"))
    out = run(store, deps(muse, cards, clock), tmp_path)
    assert "renew_verified" in out["status"] and ka(store, it["id"])["renew"]["state"] == "done"
    _daily(store, muse, cards, clock, tmp_path, it, 10, expires="UNKNOWN", renew="NO")
    assert not cards and len(muse.rids("idle-renew-")) == 1                # listed 17 days ago, but Renew was last seen only 10 days ago: no message


def test_expired_without_renew_tells_alex_once(store, tmp_path):
    # Fails if: Muse says EXPIRED, no Renew, unreadable expiry -> renew_due false and nothing is sent (the owner doesn't know the listing is gone)
    it = listed(store)
    muse, cards, clock = Muse(), [], Clock()
    muse.status.append(("succeeded", block(it["id"], state="EXPIRED", expires="UNKNOWN", renew="NO"), "done"))
    run(store, deps(muse, cards, clock), tmp_path)
    _daily(store, muse, cards, clock, tmp_path, it, 2, state="EXPIRED", expires="UNKNOWN", renew="NO")
    assert len(cards) == 1 and "过期" in str(cards[0][1]) and not muse.rids("idle-renew-")
    # Sharing gone_told with sold / removed -> EXPIRED -> REMOVED -> EXPIRED resends the expiry card
    _daily(store, muse, cards, clock, tmp_path, it, 1, state="REMOVED", expires="UNKNOWN", renew="NO")
    _daily(store, muse, cards, clock, tmp_path, it, 1, state="EXPIRED", expires="UNKNOWN", renew="NO")
    assert [k.split(":")[2] for k, _ in cards] == ["expired", "gone"]
    # Live again then expired again: say it again
    _daily(store, muse, cards, clock, tmp_path, it, 1, expires="UNKNOWN", renew="NO")
    _daily(store, muse, cards, clock, tmp_path, it, 1, state="EXPIRED", expires="UNKNOWN", renew="NO")
    assert [k.split(":")[2] for k, _ in cards] == ["expired", "gone", "expired"]


def test_expired_with_renew_not_stated_is_not_told(store, tmp_path):
    # Fails if: unstated RENEW is treated as NO -> an EXPIRED reply missing the field tells the owner to relist (the original might still be renewable)
    it = listed(store)
    muse, cards, clock = Muse(), [], Clock()
    muse.status.append(("succeeded", f"REF: {it['id']}\nSTATUS: EXPIRED\nEXPIRES: UNKNOWN\nPRICE: 200", "done"))
    run(store, deps(muse, cards, clock), tmp_path)
    assert not cards


def test_noexp_timer_counts_from_renew_seen_in_legacy_or_expired_status(store, tmp_path):
    # Fails if: the 14-day timer only considers Renew read in post-upgrade ACTIVE states -> Renew read in a pre-upgrade stored state / in EXPIRED
    # doesn't count, so an old listing that just showed Renew gets a false "no Renew for 14 days" on the next ACTIVE / UNKNOWN / NO
    it = listed(store)
    clock = Clock(T0 + timedelta(days=30))
    _set_ka(store, it["id"], since=T0.isoformat(),
            status={"state": "ACTIVE", "expires": None, "renew": True, "at": (clock() - timedelta(days=1)).isoformat()})
    muse, cards = Muse(), []
    muse.status.append(("succeeded", block(it["id"], expires="UNKNOWN", renew="NO"), "done"))
    run(store, deps(muse, cards, clock), tmp_path)
    assert not cards
    it2 = listed(store, name="lamp")
    _set_ka(store, it2["id"], since=T0.isoformat(),
            status={"state": "EXPIRED", "expires": "2026-12-09", "renew": False, "at": (clock() - timedelta(days=1)).isoformat()})
    clock.add(hours=2)
    muse.status.append(("succeeded", block(it2["id"], expires="UNKNOWN", renew="NO"), "done"))
    run(store, deps(muse, cards, clock), tmp_path)
    assert not cards


def test_renew_retry_after_renew_gone_is_not_verified_by_renew_gone(store, tmp_path):
    # Fails if: first triggered by RENEW YES but unsent (todo), retried only because expiry is near with Renew gone -> read-back still uses the first
    # baseline, and a later ACTIVE / UNKNOWN / NO records an unconfirmed renewal as done
    it = listed(store)
    clock = Clock()
    _set_ka(store, it["id"], renew={"state": "todo", "tries": 1, "for": "noexp", "old_expires": None, "round": 1,
                                    "renew_seen": True, "at": (clock() - timedelta(hours=2)).isoformat()})
    muse, cards = Muse(), []
    muse.status.append(("succeeded", block(it["id"], expires="2026-11-12", renew="NO"), "done"))
    muse.renew.append(("succeeded", "RENEWED: yes", "done"))
    run(store, deps(muse, cards, clock), tmp_path)
    r = ka(store, it["id"])["renew"]
    assert r["state"] == "claimed" and r["old_expires"] == "2026-11-12" and r["renew_seen"] is False
    clock.add(hours=1, minutes=5)
    muse.status.append(("succeeded", block(it["id"], expires="UNKNOWN", renew="NO"), "done"))
    run(store, deps(muse, cards, clock), tmp_path)
    assert ka(store, it["id"])["renew"]["state"] == "claimed"              # unconfirmed, still awaiting read-back (timeout gives a red card)


def test_renew_field_with_extra_words_is_not_a_clear_no():
    # Fails if: "RENEW: NO, could not verify" is taken as an explicit NO by its first word -> may falsely confirm renewal / tell the owner to relist
    got, _ = K.parse_status("REF: idle-aaaa1111\nSTATUS: ACTIVE\nEXPIRES: UNKNOWN\nPRICE: 15\nRENEW: NO, could not verify",
                            ["idle-aaaa1111"])
    assert got["idle-aaaa1111"]["renew"] is None
    got, _ = K.parse_status(block("idle-aaaa1111", renew="No."), ["idle-aaaa1111"])
    assert got["idle-aaaa1111"]["renew"] is False


def test_renew_retry_with_changed_expiry_uses_current_period(store, tmp_path):
    # Fails if: expiry changed on retry, old_expires followed but the period (for) stayed the first one -> after an unknown outcome and cooldown, an already-seen expiry counts as a new period
    it = listed(store)
    clock = Clock()
    _set_ka(store, it["id"], renew={"state": "todo", "tries": 1, "for": "2026-11-12", "old_expires": "2026-11-12", "round": 1,
                                    "at": (clock() - timedelta(hours=2)).isoformat()})
    muse, cards = Muse(), []
    muse.status.append(("succeeded", block(it["id"], expires="2026-11-13", renew="NO"), "done"))
    muse.renew.append(("succeeded", "RENEWED: yes", "done"))
    run(store, deps(muse, cards, clock), tmp_path)
    r = ka(store, it["id"])["renew"]
    assert r["for"] == "2026-11-13" and r["old_expires"] == "2026-11-13" and "2026-11-13" in muse.rids("idle-renew-")[0]


def test_status_asked_before_renew_is_not_readback(store, tmp_path):
    # Fails if: a status question sent before renewal but fetched by peek after it has its ACTIVE / RENEW NO taken as read-back and recorded done
    it = listed(store)
    clock = Clock()
    _set_ka(store, it["id"], renew={"state": "claimed", "for": "noexp", "old_expires": None, "renew_seen": True,
                                    "rid": "idle-renew-x", "at": clock().isoformat()})
    muse, cards = Muse(), []
    reply = block(it["id"], expires="UNKNOWN", renew="NO")
    clock.add(hours=2)
    d = deps(muse, cards, clock)
    K._on_status(store, reply, "idle-ka-old", [it["id"]], d, asked=(clock() - timedelta(hours=3)).isoformat())
    assert ka(store, it["id"])["renew"]["state"] == "claimed"
    K._on_status(store, reply, "idle-ka-new", [it["id"]], d, asked=clock().isoformat())
    assert ka(store, it["id"])["renew"]["state"] == "done"


def test_noexp_timer_breaks_on_removed_or_unstated_renew(store, tmp_path):
    # Fails if: REMOVED / UNKNOWN / unstated RENEW keep the timer running -> the first check after going live again falsely reports "no Renew for 14 days"
    for gap in (dict(state="REMOVED", expires="UNKNOWN", renew="NO"), dict(expires="UNKNOWN", renew="")):
        it = listed(store, name=f"x{len(gap)}")
        muse, cards, clock = Muse(), [], Clock()
        muse.status.append(("succeeded", block(it["id"], expires="UNKNOWN", renew="NO"), "done"))
        run(store, deps(muse, cards, clock), tmp_path)
        _daily(store, muse, cards, clock, tmp_path, it, 9, expires="UNKNOWN", renew="NO")
        _daily(store, muse, cards, clock, tmp_path, it, 1, **gap)
        _daily(store, muse, cards, clock, tmp_path, it, 6, expires="UNKNOWN", renew="NO")
        assert not [k for k, _ in cards if "noexp-stale" in k], gap


def test_unsent_expired_card_is_dropped_when_listing_active_again(store, tmp_path):
    # Fails if: an unsent expiry card stays queued, and a later live reading only clears expired_told, resending the old card telling the owner to relist a live listing
    it = listed(store)
    muse, cards, clock = Muse(), [], Clock()
    muse.status.append(("succeeded", block(it["id"], state="EXPIRED", expires="UNKNOWN", renew="NO"), "done"))
    run(store, deps(muse, cards, clock, fail_send=True), tmp_path)
    assert [n["key"] for n in ka(store, it["id"])["notices"]]
    clock.add(days=1)                                                      # Feishu keeps failing until a live status is read
    muse.status.append(("succeeded", block(it["id"], expires="UNKNOWN", renew="NO"), "done"))
    run(store, deps(muse, cards, clock, fail_send=True), tmp_path)
    clock.add(minutes=15)
    run(store, deps(muse, cards, clock), tmp_path)
    assert not [k for k, _ in cards if ":expired:" in k] and not ka(store, it["id"]).get("notices")


# ---------- follow-ups fixed along the way: late renewal approvals ----------

def _late_renew(store, tmp_path, *approvals):
    """The renewal request didn't finish replying that round → later rounds handle the late approval sheet."""
    it = listed(store)
    muse, cards, clock = Muse(), [], Clock()
    muse.status.append(("succeeded", block(it["id"], expires="2026-11-12"), "done"))
    muse.renew.append(("succeeded", "", "streaming"))
    d = deps(muse, cards, clock)
    d.approve = Approver(*approvals)
    run(store, d, tmp_path)
    assert ka(store, it["id"])["renew"]["state"] == "claimed"
    clock.add(minutes=10)
    return it, d, cards, clock


def test_late_renew_approval_never_denies_another_items_sheet(store, tmp_path):
    # the sheet on screen may be another item's renewal; checked against this item's expectation without mismatch=skip → denies the other item's correct approval → red
    it, d, _cards, _clock = _late_renew(store, tmp_path, decided("skip", "标题对不上"))
    run(store, d, tmp_path)
    (_, expect), = d.approve.calls
    assert expect["kind"] == "renew" and expect["mismatch"] == "skip"


@pytest.mark.parametrize("state", ["SOLD", "REMOVED"])
def test_late_renew_approval_is_not_clicked_once_listing_is_gone(store, tmp_path, state):
    # latest reading is sold / removed and the old renewal sheet is still approved → red; tell Alex once, then stop looking
    it, d, cards, clock = _late_renew(store, tmp_path, decided("allow"))
    row = store.get(it["id"])
    k = K._ka(row)
    K._save(store, row, {**k, "status": {**k["status"], "state": state, "at": clock().isoformat()}})
    out = run(store, d, tmp_path)
    assert out[f"renew:{it['id']}"] == "renew_late_gone" and not d.approve.calls
    assert len([key for key, _ in cards if ":renewgone:" in key]) == 1
    clock.add(minutes=10)
    run(store, d, tmp_path)
    assert not d.approve.calls and len([key for key, _ in cards if ":renewgone:" in key]) == 1


def test_late_renew_approval_waits_while_not_due(store, tmp_path):
    # ⛔ no tap when the reading no longer meets renewal conditions (expiry far off, no Renew)
    it, d, _cards, clock = _late_renew(store, tmp_path, decided("allow"))
    row = store.get(it["id"])
    k = K._ka(row)
    K._save(store, row, {**k, "status": {**k["status"], "expires": "2026-12-30", "renew": False, "at": clock().isoformat()}})
    run(store, d, tmp_path)
    assert not d.approve.calls


def test_each_status_question_has_its_own_text(store):
    # peek matches replies by the question text; two identical asks of the same batch would pick up the pre-renewal RENEW: NO → red
    items = [listed(store)]
    assert K.status_prompt(items, "11100900") != K.status_prompt(items, "11101000")


@pytest.mark.parametrize("first", [decided("skip", "标题对不上"), ("failed", {}, "手机忙")])
def test_late_renew_keeps_looking_after_another_sheet_or_busy_phone(store, tmp_path, first):
    # another item's sheet / a failed tap recorded as "handled", so this item's sheet pops up later unseen → red
    it, d, cards, clock = _late_renew(store, tmp_path, first, decided("allow"))
    run(store, d, tmp_path)
    clock.add(minutes=10)
    out = run(store, d, tmp_path)
    assert out[f"renew:{it['id']}"] == "renew_late_allow" and len(d.approve.calls) == 2


def test_late_renew_click_without_recorded_result_is_never_repeated(store, tmp_path, monkeypatch):
    # the process dies after tapping the late sheet, before storing the result: the next round taps with a new request_id = may approve the renewal twice → red
    it, d, cards, clock = _late_renew(store, tmp_path, decided("allow"), decided("allow"))
    real, calls = K._save, []

    def dies_after_click(*a, **kw):
        if d.approve.calls and not calls:
            calls.append(1)
            raise RuntimeError("进程中断")
        return real(*a, **kw)
    monkeypatch.setattr(K, "_save", dies_after_click)
    run(store, d, tmp_path)
    assert calls and len(d.approve.calls) == 1
    clock.add(minutes=10)
    out = run(store, d, tmp_path)
    assert out[f"renew:{it['id']}"] == "renew_late_unknown" and len(d.approve.calls) == 1
    assert len([key for key, _ in cards if ":renewallow:" in key]) == 1
    assert ka(store, it["id"])["renew"]["approve"]["decision"] == "unknown"


def test_bad_reading_time_never_blocks_pending_status_peek(store, tmp_path):
    # one item's reading time is broken: looking up the previous line / expiry cleanup ⛔ raising along with it (happened when sorted early in the graph migration) → red
    it = listed(store)
    row = store.get(it["id"])
    K._save(store, row, {**K._ka(row), "status": {"at": "not-a-time", "state": "ACTIVE"}})
    st = {"pending": {"at": (T0 - timedelta(days=1)).isoformat(), "sent": "x", "rid": "r", "refs": []}}
    assert K._check(store, store.list("listed"), st, deps(Muse(), [], Clock())) == "status_gave_up" and not st.get("pending")
