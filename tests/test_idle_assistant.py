# -*- coding: utf-8 -*-
"""Automatic answers to the Facebook Marketplace Assistant: "Have you sold this item?" is not treated as a buyer and raises no "your call";
Gideon replies "not sold yet" via Muse from its own records, done only when the platform item reads back as no longer pending; asks Alex only if the records are unclear.
Replay of a real reply shape. DB is the throwaway PG of tests/pgtmp.py; Muse / card sending all fake, ⛔ no phone, no network."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from gideon.dev import backlogdb as BD
from gideon.idle import keepalive_assistant as A
from gideon.idle import buyers as B
from gideon.idle import keepalive as K
from gideon.idle import publish as P
from gideon.idle.store import Store

NOW = datetime(2026, 12, 21, 20, 0, tzinfo=timezone.utc)      # local 12:00
TITLE = "White Clip-On Lamp Holder with Inline Switch"
# Real reply shape: a Note line first, the title has an extra Desk, ACTION asks for the owner's call
REAL = ("Note: no buyer messages — the only new conversation since 19:28 UTC is Facebook's own Marketplace Assistant bot "
        "(19:57 UTC), not a buyer.\nITEM: White Clip-On Desk Lamp Holder with Inline Switch\n"
        "BUYER: Facebook Marketplace Assistant\nBUYER_SAID: It looks like you listed this item over 2 weeks ago. "
        "Have you sold this item?\nMUSE_REPLIED: NONE\nACTION: OWNER confirm sold or not")


@pytest.fixture
def store(pgdb):
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    return Store(c.pg("gideon_rw", name))


def listed(store, title=TITLE, floor=10, price=15):
    it = store.add(name="夹式灯座", floor_cad=floor)
    store.transition(it["id"], "researched", research={})
    d = {"title": title, "price_cad": price, "floor_cad": floor,
         "publish": {"final": {"title": title, "price_cad": price}, "sent_at": (NOW - timedelta(days=13)).isoformat()}}
    store.transition(it["id"], "drafted", draft=d)
    store.transition(it["id"], "approved", expect="drafted")
    return store.transition(it["id"], "listed")


class Clock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t

    def add(self, **kw):
        self.t += timedelta(**kw)


class Muse:
    """Replies by rid prefix: inbox / ka (status check) / asst (answer the platform); unscripted ones reply OK / RULES OK."""

    def __init__(self):
        self.q = {"idle-inbox-": [], "idle-ka-": [], "idle-asst-": []}
        self.said = []

    def chat(self, text, rid):
        self.said.append((rid, text))
        for pre, q in self.q.items():
            if rid.startswith(pre) and q:
                st, reply, rs = q.pop(0)
                return st, ({"reply": reply, "reply_status": rs} if st == "succeeded" else {}), "msg"
        return "succeeded", {"reply": "RULES OK" if rid.startswith("idle-rules-") else "OK", "reply_status": "done"}, ""

    def peek(self, sent, rid):
        return {"found": False}

    def rids(self, pre):
        return [r for r, _ in self.said if r.startswith(pre)]


def status_reply(ref, *, state="ACTIVE", assistant="PENDING", expires="UNKNOWN", renew="NO", price=15):
    return ("succeeded", f"REF: {ref}\nSTATUS: {state}\nEXPIRES: {expires}\nPRICE: {price}\nRENEW: {renew}\n"
                         f"ASSISTANT: {assistant}", "done")


def mk(store, tmp_path):
    muse, cards, clock = Muse(), [], Clock()

    def send_card(card, key):
        cards.append((key, card))
        return f"om_{len(cards)}"
    d = P.Deps(chat=muse.chat, peek=muse.peek, send_card=send_card, now=clock, push_photos=lambda it: pytest.fail("no photo push"))

    def buyers():
        return B.tick(store, d, state_path=tmp_path / "b.json")

    def keepalive():
        return K.tick(store, d, state_path=tmp_path / "k.json")
    return muse, cards, clock, buyers, keepalive


def ka(store, iid):
    return store.get(iid)["draft"].get("keepalive") or {}


# ---------- pure functions ----------

def test_is_platform_by_sender_or_fixed_sentence_not_by_buyer_words():
    # Red if: the platform bot is not recognized and "your call" is pushed as for a buyer; or a real buyer's "Is this still available?" is swallowed as platform too
    assert A.is_platform({"buyer": "Facebook Marketplace Assistant", "said": "anything"})
    assert A.is_platform({"buyer": "", "said": "It looks like you listed this item over 2 weeks ago. Have you sold this item?"})
    assert not A.is_platform({"buyer": "Kim", "said": "Have you sold this item? I want it, can I come now?"})
    quoted = "It looks like you listed this item over 2 weeks ago. Have you sold this item? I can give you 10 if still there"
    assert not A.is_platform({"buyer": "Kim", "said": quoted}) and A.kind({"said": quoted}) == "other"   # a real person quoting the platform line and then offering ≠ platform
    assert not A.is_platform({"buyer": "Sam", "said": "Is this still available?"})
    assert A.kind({"buyer": "Facebook Marketplace Assistant", "said": "Have you sold this item?"}) == "other"    # Red if: display names can be faked; not the whole fixed sentence ⛔ no auto answer
    fixed = "It looks like you listed this item over 2 weeks ago. Have you sold this item?"
    assert A.kind({"buyer": "Facebook Marketplace Assistant", "said": fixed}) == "sold_prompt"
    assert A.kind({"buyer": "Facebook Marketplace Assistant", "said": "Your listing was removed"}) == "other"


def test_match_loose_picks_unique_closest_title_or_single_listing_never_guesses_between_two():
    # Red if: one extra word (Desk) in the platform title fails to match → item_id empty, no answer; or a guess when two items look alike
    a = {"id": "idle-a", "draft": {}}
    b = {"id": "idle-b", "draft": {}}
    titles = lambda it: {"idle-a": [TITLE], "idle-b": ["Sony WH-1000XM4 headphones"]}[it["id"]]
    assert A.match_loose("White Clip-On Desk Lamp Holder with Inline Switch", [a, b], titles) == "idle-a"
    assert A.match_loose("Totally different thing", [a, b], titles) == ""
    dh = {"id": "idle-d", "draft": {}}
    assert A.match_loose("Desk Lamp Holder Black", [dh], lambda it: ["Desk Lamp Holder"]) == ""      # Red if: an ad with one extra word not in the records (0.75) gets bound
    assert A.match_loose("White Clip-On Desk Lamp Holder with Inline Switch", [a], titles) == "idle-a"   # real case (0.875) still recognized
    assert A.match_loose("Totally different thing", [a], titles) == ""      # even with one item listed, no guessing: the platform may ask about an ad Gideon doesn't manage
    same = lambda it: [TITLE]
    assert A.match_loose(TITLE, [a, b], same) == ""        # two equally alike → no guess
    lamp = {"id": "idle-l", "draft": {}}
    holder = {"id": "idle-h", "draft": {}}
    tt = lambda it: {"idle-l": ["Desk Lamp", "Desk Lamp"], "idle-h": ["Desk Lamp Holder"]}[it["id"]]
    assert A.match_loose("Desk Lamp Holder", [lamp, holder], tt) == "idle-h"    # Red if: containment matching lets the earlier Desk Lamp grab it


def test_parse_status_reads_assistant_key_only_when_present():
    # Red if: an old reply without an ASSISTANT field is recorded as assistant=NONE → taken as readback; or one with a note is accepted
    ref = "idle-aaaa1111"
    got, ok = K.parse_status(f"REF: {ref}\nSTATUS: ACTIVE\nEXPIRES: UNKNOWN\nPRICE: 9\nRENEW: NO\nASSISTANT: PENDING", [ref])
    assert ok and got[ref]["assistant"] == "PENDING"
    got, _ = K.parse_status(f"REF: {ref}\nSTATUS: ACTIVE\nEXPIRES: UNKNOWN\nPRICE: 9\nRENEW: NO\nASSISTANT: none.", [ref])
    assert got[ref]["assistant"] == "NONE"
    got, _ = K.parse_status(f"REF: {ref}\nSTATUS: ACTIVE\nEXPIRES: UNKNOWN\nPRICE: 9\nRENEW: NO", [ref])
    assert "assistant" not in got[ref]
    got, _ = K.parse_status(f"REF: {ref}\nSTATUS: ACTIVE\nPRICE: 9\nASSISTANT: maybe", [ref])
    assert "assistant" not in got[ref]
    got, _ = K.parse_status(f"REF: {ref}\nSTATUS: ACTIVE\nPRICE: 9\nASSISTANT: NONE, could not verify the inbox", [ref])
    assert "assistant" not in got[ref]                                     # NONE with a note doesn't count as readback


# ---------- replay: platform asks → no card, answer from records, read back ----------

def test_replay_1221_assistant_question_is_answered_from_records_not_pushed_to_alex(store, tmp_path):
    # Red if: still treated as a buyer → a "your call" card is pushed; or counted as fine without answering / without readback
    it = listed(store)
    muse, cards, clock, buyers, keepalive = mk(store, tmp_path)
    muse.q["idle-inbox-"].append(("succeeded", REAL, "done"))
    buyers()
    assert not [1 for k, c in cards if k.startswith("idle-inbox:")]            # no buyer digest / decision card
    assert "拍板" not in str([c for _, c in cards])
    assert store.pg.run("SELECT count(*) FROM gideon.idle_convo;").strip() == "0"
    p = ka(store, it["id"])["assistant"]["pending"]
    assert p["state"] == "todo" and "Have you sold" in p["said"] and ka(store, it["id"])["check_now"]
    # same keepalive round: read status first (Muse says listed, platform item pending), then answer "not sold yet" from records
    clock.add(minutes=1)
    muse.q["idle-ka-"].append(status_reply(it["id"], assistant="PENDING"))
    out = keepalive()
    asst = muse.rids("idle-asst-")
    assert len(asst) == 1 and out[f"assistant:{it['id']}"] == "assistant_claimed"
    said = dict(muse.said)[asst[0]]
    assert "NOT sold" in said and "Do not mark the item sold" in said and TITLE in said and "Have you sold this item" in said
    assert ka(store, it["id"])["assistant"]["pending"]["state"] == "claimed" and not muse.rids("idle-renew-")
    assert "check_now" not in ka(store, it["id"])
    # ask again an hour later: the item is no longer pending → readback done, record verified_at (the 14 days without a Renew card count from here)
    clock.add(hours=1, minutes=1)
    muse.q["idle-ka-"].append(status_reply(it["id"], assistant="NONE"))
    keepalive()
    a = ka(store, it["id"])["assistant"]
    assert a["pending"]["state"] == "done" and a["verified_at"] and len(muse.rids("idle-asst-")) == 1
    assert K.noexp_since(store.get(it["id"]), ka(store, it["id"])) >= datetime.fromisoformat(a["verified_at"])
    assert not [1 for k, c in cards if "asst" in k]                           # never bothers Alex
    clock.add(hours=25)                                                        # another tick doesn't re-answer
    muse.q["idle-ka-"].append(status_reply(it["id"], assistant="NONE"))
    keepalive()
    assert len(muse.rids("idle-asst-")) == 1


def test_assistant_message_is_never_owner_even_if_muse_flags_it_and_unmatched_stays_in_others(store, tmp_path):
    # Red if: an unidentifiable item (neither of two) goes the old way with OWNER → decision card; platform messages must have action cleared and stay under "其它" so Alex sees them
    listed(store)
    listed(store, title="Sony WH-1000XM4 headphones")
    muse, cards, clock, buyers, _ = mk(store, tmp_path)
    muse.q["idle-inbox-"].append(("succeeded", REAL.replace("White Clip-On Desk Lamp Holder", "Mystery Gadget Zeta"), "done"))
    buyers()
    dig = [c for k, c in cards if k.startswith("idle-inbox:")]
    assert len(dig) == 1 and "要你拍板" not in str(dig[0]) and "其它" in str(dig[0]) and "Have you sold" in str(dig[0])


def test_other_platform_notice_is_info_only_never_auto_answered(store, tmp_path):
    # Red if: a platform message other than "sold?" (removal / violation) is auto-answered as a question, or raises a decision
    it = listed(store)
    muse, cards, clock, buyers, _ = mk(store, tmp_path)
    muse.q["idle-inbox-"].append(("succeeded", REAL.replace("It looks like you listed this item over 2 weeks ago. Have you sold "
                                                            "this item?", "Your listing may go against our policy."), "done"))
    buyers()
    dig = [c for k, c in cards if k.startswith("idle-inbox:")]
    assert len(dig) == 1 and "要你拍板" not in str(dig[0])
    assert "assistant" not in ka(store, it["id"])


def test_same_assistant_message_same_day_registered_once(store, tmp_path):
    # Red if: registered again on every conversation read → answered many times a day
    it = listed(store)
    muse, cards, clock, buyers, keepalive = mk(store, tmp_path)
    muse.q["idle-inbox-"].append(("succeeded", REAL, "done"))
    buyers()
    sig1 = ka(store, it["id"])["assistant"]["pending"]["sig"]
    clock.add(hours=3)
    muse.q["idle-inbox-"].append(("succeeded", REAL, "done"))
    buyers()
    a = ka(store, it["id"])["assistant"]
    assert a["pending"]["sig"] == sig1 and len(a["seen"]) == 1
    cur = store.get(it["id"])                                                  # the first is handled (done); the same line is read again later
    k0 = dict(cur["draft"]["keepalive"])
    k0["assistant"]["pending"]["state"] = "done"
    store.transition(it["id"], "listed", expect="listed", expect_rev=cur["rev"], draft={**cur["draft"], "keepalive": k0})
    clock.add(days=3)                                                          # re-reading across days: registered once within 7 days (red: keyed by handling day → new signature, answered again)
    muse.q["idle-inbox-"].append(("succeeded", REAL, "done"))
    buyers()
    assert ka(store, it["id"])["assistant"]["pending"]["state"] == "done"      # not re-registered as todo


def test_second_question_while_first_is_live_stays_in_digest_not_dropped(store, tmp_path):
    # Red if: busy counts as registered → another platform message for the same item is neither queued nor digested (query cursor has advanced, lost for good)
    it = listed(store)
    muse, cards, clock, buyers, keepalive = mk(store, tmp_path)
    muse.q["idle-inbox-"].append(("succeeded", REAL, "done"))
    buyers()
    clock.add(hours=3)
    other = REAL.replace("It looks like you listed this item over 2 weeks ago. Have you sold this item?",
                         "Have you sold this item? Reply to keep your listing active.")
    muse.q["idle-inbox-"].append(("succeeded", other, "done"))
    buyers()
    dig = [c for k, c in cards if k.startswith("idle-inbox:")]
    assert len(dig) == 1 and "keep your listing active" in str(dig[0]) and "要你拍板" not in str(dig[0])


def test_status_already_clear_is_not_answered_and_renew_waits_after_answer(store, tmp_path):
    # Red if: answers although ASSISTANT: NONE was read (Alex answered already); after answering, the pre-answer cached RENEW: YES triggers renewal in the same round
    it = listed(store)
    muse, cards, clock, buyers, keepalive = mk(store, tmp_path)
    muse.q["idle-inbox-"].append(("succeeded", REAL, "done"))
    buyers()
    clock.add(minutes=1)
    muse.q["idle-ka-"].append(status_reply(it["id"], assistant="NONE"))
    out = keepalive()
    assert out[f"assistant:{it['id']}"] == "assistant_already_clear" and not muse.rids("idle-asst-")


def test_renew_not_called_in_same_round_after_answering_platform_question(store, tmp_path):
    # Red if: after answering the platform, the same round still renews on the cached RENEW: YES (the answer may have picked Renew / be awaiting approval)
    it = listed(store)
    muse, cards, clock, buyers, keepalive = mk(store, tmp_path)
    muse.q["idle-inbox-"].append(("succeeded", REAL, "done"))
    buyers()
    clock.add(minutes=1)
    muse.q["idle-ka-"].append(status_reply(it["id"], assistant="PENDING", renew="YES"))
    out = keepalive()
    assert out[f"assistant:{it['id']}"] == "assistant_claimed" and not muse.rids("idle-renew-")
    clock.add(hours=1, minutes=1)                     # new reading after answering: platform item cleared, Renew still there → renew as usual
    muse.q["idle-ka-"].append(status_reply(it["id"], assistant="NONE", renew="YES"))
    keepalive()
    assert len(muse.rids("idle-renew-")) == 1


def test_muse_reads_sold_but_we_say_listed_asks_alex_does_not_answer(store, tmp_path):
    # Red if: still auto-replies "not sold yet" when Muse reads sold while the DB says for sale (buyers would think it is still on)
    it = listed(store)
    muse, cards, clock, buyers, keepalive = mk(store, tmp_path)
    muse.q["idle-inbox-"].append(("succeeded", REAL, "done"))
    buyers()
    clock.add(minutes=1)
    muse.q["idle-ka-"].append(status_reply(it["id"], state="SOLD"))
    out = keepalive()
    assert not muse.rids("idle-asst-") and out[f"assistant:{it['id']}"] == "assistant_owner"
    assert ka(store, it["id"])["assistant"]["pending"]["state"] == "owner"
    assert [1 for k, _ in cards if "asst-owner" in k]


def test_no_fresh_status_for_a_day_asks_alex(store, tmp_path):
    # Red if: waits forever without a new status / or answers blind without reading one
    it = listed(store)
    muse, cards, clock, buyers, keepalive = mk(store, tmp_path)
    muse.q["idle-inbox-"].append(("succeeded", REAL, "done"))
    buyers()
    clock.add(minutes=1)
    muse.q["idle-ka-"].append(("succeeded", "I can't see your listings.", "done"))      # unrecognized → no new reading
    keepalive()
    assert not muse.rids("idle-asst-") and ka(store, it["id"])["assistant"]["pending"]["state"] == "todo"
    clock.add(hours=25)
    muse.q["idle-ka-"].append(("succeeded", "I can't see your listings.", "done"))
    out = keepalive()
    assert out[f"assistant:{it['id']}"] == "assistant_owner" and not muse.rids("idle-asst-")


def test_answer_failed_retries_with_new_rid_then_red_card_never_resent(store, tmp_path):
    # Red if: failed isn't retried with a new rid (the executor replays the old receipt) / retries uncapped
    it = listed(store)
    muse, cards, clock, buyers, keepalive = mk(store, tmp_path)
    muse.q["idle-inbox-"].append(("succeeded", REAL, "done"))
    buyers()
    clock.add(minutes=1)
    muse.q["idle-ka-"].append(status_reply(it["id"]))
    muse.q["idle-asst-"] += [("failed", "", ""), ("failed", "", ""), ("failed", "", "")]
    keepalive()
    clock.add(minutes=15)
    keepalive()
    clock.add(minutes=15)
    out = keepalive()
    rids = muse.rids("idle-asst-")
    assert len(rids) == 3 and len(set(rids)) == 3 and out[f"assistant:{it['id']}"] == "assistant_failed"
    assert [1 for k, _ in cards if "asst-failed" in k]
    clock.add(hours=2)
    keepalive()
    assert len(muse.rids("idle-asst-")) == 3          # no more calls after failures


def test_answer_unknown_result_is_red_card_and_not_resent(store, tmp_path):
    # Red if: an unknown outcome (timeout etc.) is taken as not sent and resent → the platform question answered twice
    it = listed(store)
    muse, cards, clock, buyers, keepalive = mk(store, tmp_path)
    muse.q["idle-inbox-"].append(("succeeded", REAL, "done"))
    buyers()
    clock.add(minutes=1)
    muse.q["idle-ka-"].append(status_reply(it["id"]))
    muse.q["idle-asst-"].append(("unknown", "", ""))
    out = keepalive()
    assert out[f"assistant:{it['id']}"] == "assistant_unknown" and [1 for k, _ in cards if "asst-unknown" in k]
    clock.add(hours=2)
    keepalive()
    assert len(muse.rids("idle-asst-")) == 1


def test_crash_after_sent_is_unknown_not_resent(store, tmp_path):
    # Red if: stored as sent before calling: crashing in between (sent left in the DB) resends next round
    it = listed(store)
    muse, cards, clock, buyers, keepalive = mk(store, tmp_path)
    muse.q["idle-inbox-"].append(("succeeded", REAL, "done"))
    buyers()
    cur = store.get(it["id"])
    k0 = dict(cur["draft"]["keepalive"])
    k0["assistant"]["pending"]["state"] = "sent"
    store.transition(it["id"], "listed", expect="listed", expect_rev=cur["rev"], draft={**cur["draft"], "keepalive": k0})
    clock.add(minutes=1)
    muse.q["idle-ka-"].append(status_reply(it["id"]))
    out = keepalive()
    assert out[f"assistant:{it['id']}"] == "assistant_unknown" and not muse.rids("idle-asst-")


def test_muse_cannot_answer_is_red_card(store, tmp_path):
    # Red if: Muse says CANNOT and it is still taken as answered, awaiting readback
    it = listed(store)
    muse, cards, clock, buyers, keepalive = mk(store, tmp_path)
    muse.q["idle-inbox-"].append(("succeeded", REAL, "done"))
    buyers()
    clock.add(minutes=1)
    muse.q["idle-ka-"].append(status_reply(it["id"]))
    muse.q["idle-asst-"].append(("succeeded", "CANNOT: the conversation is not in my inbox", "done"))
    out = keepalive()
    assert out[f"assistant:{it['id']}"] == "assistant_failed" and [1 for k, _ in cards if "asst-failed" in k]


def test_claimed_without_readback_times_out_to_red_card(store, tmp_path):
    # Red if: Muse says answered but the platform item stays pending / unreadable and nobody tells Alex
    it = listed(store)
    muse, cards, clock, buyers, keepalive = mk(store, tmp_path)
    muse.q["idle-inbox-"].append(("succeeded", REAL, "done"))
    buyers()
    clock.add(minutes=1)
    muse.q["idle-ka-"].append(status_reply(it["id"]))
    keepalive()
    for _ in range(3):
        clock.add(hours=17)
        muse.q["idle-ka-"].append(("succeeded", "I can't see your listings.", "done"))      # platform item unreadable: no re-ask, just time out
        keepalive()
    assert ka(store, it["id"])["assistant"]["pending"]["state"] == "failed"
    assert [1 for k, _ in cards if "asst-unverified" in k]
    assert len(muse.rids("idle-asst-")) == 1


def test_status_active_without_assistant_cell_does_not_answer_and_cannot_block_blocks_none(store, tmp_path):
    # Red if: answers blind with ASSISTANT missing; accepts NONE as closed when the block also says CANNOT; after answering, still renews while the item is PENDING
    ref = "idle-aaaa1111"
    got, _ = K.parse_status(f"REF: {ref}\nSTATUS: ACTIVE\nPRICE: 9\nASSISTANT: NONE\nCANNOT: read Messenger", [ref])
    assert "assistant" not in got[ref]
    it = listed(store)
    muse, cards, clock, buyers, keepalive = mk(store, tmp_path)
    muse.q["idle-inbox-"].append(("succeeded", REAL, "done"))
    buyers()
    clock.add(minutes=1)
    muse.q["idle-ka-"].append(("succeeded", f"REF: {it['id']}\nSTATUS: ACTIVE\nEXPIRES: UNKNOWN\nPRICE: 15\nRENEW: NO", "done"))
    keepalive()
    assert not muse.rids("idle-asst-") and ka(store, it["id"])["assistant"]["pending"]["state"] == "todo"
    clock.add(hours=21)                      # next daily check
    muse.q["idle-ka-"].append(status_reply(it["id"], assistant="PENDING"))
    keepalive()
    assert len(muse.rids("idle-asst-")) == 1
    clock.add(hours=2)                       # answered but still PENDING (maybe awaiting approval) + Renew → no ordinary renewal
    muse.q["idle-ka-"].append(status_reply(it["id"], assistant="PENDING", renew="YES"))
    keepalive()
    assert not muse.rids("idle-renew-")


def test_status_and_inbox_prompts_fit_muse_limit_with_full_batch():
    # Red if: no ASSISTANT question in the readback → never read back; a full batch prompt (8 items × 80-char titles) exceeds muse.chat's 1500 limit → the batch never sends and repeats
    its = [{"id": "idle-%08x" % (i + 0xabcdef00), "name": "x", "draft": {"title": "T" * 80}} for i in range(K.MAX_ITEMS)]
    t = K.status_prompt(its, "12220113")
    assert "ASSISTANT: PENDING" in t and len(t) <= 1500
    assert len(B.inbox_prompt(NOW, ["T" * 80] * B.INBOX_BATCH)) <= 1500


def test_exact_title_with_different_word_order_beats_word_set_tie():
    # Red if: pure word-set matching ties "USB-C to HDMI Adapter" with "HDMI to USB-C Adapter" → even the exact platform title can't register
    a = {"id": "idle-a", "draft": {}}
    b = {"id": "idle-b", "draft": {}}
    tt = lambda it: {"idle-a": ["USB-C to HDMI Adapter"], "idle-b": ["HDMI to USB-C Adapter"]}[it["id"]]
    assert A.match_loose("HDMI to USB-C Adapter", [a, b], tt) == "idle-b"


def test_legacy_list_seen_and_reused_text_after_window_get_new_rid(store, tmp_path):
    # Red if: the old list-form seen → dict() raises ValueError, never registers; a same-text question after 7 days reuses the old rid → the executor replays the receipt, Muse gets nothing
    it = listed(store)
    cur = store.get(it["id"])
    k0 = {"assistant": {"seen": ["abc"], "pending": {"state": "done", "sig": "x"}}}
    store.transition(it["id"], "listed", expect="listed", expect_rev=cur["rev"], draft={**cur["draft"], "keepalive": k0})
    muse, cards, clock, buyers, keepalive = mk(store, tmp_path)
    rids = []
    for day in (0, 10):
        clock.t = NOW + timedelta(days=day)
        muse.q["idle-inbox-"].append(("succeeded", REAL, "done"))
        buyers()
        clock.add(minutes=1)
        muse.q["idle-ka-"].append(status_reply(it["id"]))
        keepalive()
        rids = muse.rids("idle-asst-")
        cur = store.get(it["id"])
        k = dict(cur["draft"]["keepalive"])
        k["assistant"]["pending"]["state"] = "done"
        store.transition(it["id"], "listed", expect="listed", expect_rev=cur["rev"], draft={**cur["draft"], "keepalive": k})
    assert len(rids) == 2 and rids[0] != rids[1]


def test_renew_held_after_unknown_answer_until_fresh_status(store, tmp_path):
    # Red if: with an unknown answer outcome, the cached RENEW: YES still renews in the same round (the platform may have renewed)
    it = listed(store)
    muse, cards, clock, buyers, keepalive = mk(store, tmp_path)
    muse.q["idle-inbox-"].append(("succeeded", REAL, "done"))
    buyers()
    clock.add(minutes=1)
    muse.q["idle-ka-"].append(status_reply(it["id"], assistant="PENDING", renew="YES"))
    muse.q["idle-asst-"].append(("unknown", "", ""))
    keepalive()
    assert not muse.rids("idle-renew-")


# ---------- leftovers: re-ask after approval expiry / don't send with a sheet on screen / platform price sync ----------

def _claimed(store, muse, clock, buyers, keepalive, it, rs="approval"):
    muse.q["idle-inbox-"].append(("succeeded", REAL, "done"))
    buyers()
    clock.add(minutes=1)
    muse.q["idle-ka-"].append(status_reply(it["id"]))
    muse.q["idle-asst-"].append(("succeeded", "[等待允许:需要批准]", rs))
    keepalive()


def test_approval_card_expired_reasks_with_new_rid_and_new_card_until_cap(store, tmp_path):
    # Red if: the flow doesn't notice an expired / vanished approval (stuck at claimed, only a red card 48 h later); the re-ask reuses the old rid and is replayed; re-asks uncapped
    it = listed(store)
    muse, cards, clock, buyers, keepalive = mk(store, tmp_path)
    _claimed(store, muse, clock, buyers, keepalive, it)
    assert len(muse.rids("idle-asst-")) == 1
    for n in (2, 3):
        clock.add(hours=1, minutes=1)
        muse.q["idle-ka-"].append(status_reply(it["id"], assistant="PENDING"))
        muse.q["idle-asst-"].append(("succeeded", "[等待允许:需要批准]", "approval"))
        keepalive()
        assert len(muse.rids("idle-asst-")) == n
    assert len(set(muse.rids("idle-asst-"))) == 3
    allow = [k for k, _ in cards if "asst-allow" in k]
    assert len(allow) == 3 and len(set(allow)) == 3            # each re-ask's reminder card has a different key, else Feishu dedups by uuid and the second never goes out
    clock.add(hours=1, minutes=1)
    muse.q["idle-ka-"].append(status_reply(it["id"], assistant="PENDING"))
    keepalive()
    assert len(muse.rids("idle-asst-")) == 3 and ka(store, it["id"])["assistant"]["pending"]["state"] == "failed"
    assert [1 for k, _ in cards if "asst-failed" in k]


def test_nothing_is_sent_to_muse_while_approval_card_is_on_screen(store, tmp_path):
    # Red if: status query / conversation read sent while an approval is still up (can't send; text stays in the input box and blocks every later message)
    it = listed(store)
    muse, cards, clock, buyers, keepalive = mk(store, tmp_path)
    _claimed(store, muse, clock, buyers, keepalive, it)
    d_peek = muse.peek
    muse.peek = lambda sent, rid: {"found": False, "status": "approval"}
    muse2, cards2, clock2 = muse, cards, clock
    d = P.Deps(chat=muse.chat, peek=muse.peek, send_card=lambda c, k: "om_x", now=clock, push_photos=lambda it: None)
    n = len(muse.said)
    clock.add(hours=3)
    out = K.tick(store, d, state_path=tmp_path / "k.json")
    assert out["status"] == "approval_held" and len(muse.said) == n
    assert B.tick(store, d, state_path=tmp_path / "b.json").get("inbox") == "inbox_held" and len(muse.said) == n
    muse.peek = d_peek                                          # approval gone → check status as usual
    clock.add(minutes=15)
    muse.q["idle-ka-"].append(status_reply(it["id"], assistant="NONE"))
    keepalive()
    assert ka(store, it["id"])["assistant"]["pending"]["state"] == "done"


def test_price_changed_on_platform_is_synced_into_record_quietly(store, tmp_path):
    # Red if: Alex changes the price in Marketplace (15 → 9) and Gideon still has 15 (idle.list reports the old one); or a card bothers him about it
    it = listed(store, floor=5)
    muse, cards, clock, buyers, keepalive = mk(store, tmp_path)
    muse.q["idle-ka-"].append(status_reply(it["id"], assistant="NONE", price=9))
    out = keepalive()
    got = store.get(it["id"])
    assert out[f"price:{it['id']}"] == "price_synced:15->9"
    assert got["draft"]["price_cad"] == 9 and got["draft"]["keepalive"]["price_cad"] == 9 and B.listed_price(got) == 9
    assert got["draft"]["keepalive"]["price_sync"] == {"from": 15.0, "to": 9.0, "at": ka(store, it["id"])["status"]["at"]}
    assert not cards
    assert f"price:{it['id']}" not in keepalive()                      # the same reading is not recorded twice


def test_price_below_floor_is_synced_and_told_once_and_unread_or_sold_price_ignored(store, tmp_path):
    # Red if: silent / resent every round when the platform price is below floor; records changed on a sold price or an unreadable one
    it = listed(store, floor=10)
    muse, cards, clock, buyers, keepalive = mk(store, tmp_path)
    muse.q["idle-ka-"].append(status_reply(it["id"], state="SOLD", assistant="NONE", price=3))
    keepalive()
    assert store.get(it["id"])["draft"]["price_cad"] == 15
    clock.add(hours=24)      # same hour of day (status checks only 9–21)
    muse.q["idle-ka-"].append(status_reply(it["id"], assistant="NONE", price="UNKNOWN"))
    keepalive()
    assert store.get(it["id"])["draft"]["price_cad"] == 15
    for _ in range(2):
        clock.add(hours=24)      # same hour of day (status checks only 9–21)
        muse.q["idle-ka-"].append(status_reply(it["id"], assistant="NONE", price=9))
        keepalive()
    assert store.get(it["id"])["draft"]["price_cad"] == 9
    assert len([1 for k, _ in cards if ":price-floor:" in k]) == 1


def test_price_cell_with_other_words_is_not_taken_as_current_price():
    # Red if: "unreadable, was C$15" has 15 extracted and overwrites the record as current price
    ref = "idle-aaaa1111"
    for cell, want in (("9", 9.0), ("C$9 CAD.", 9.0), (".99", None), ("UNKNOWN, was C$15", None), ("15 -> 9", None), ("UNKNOWN", None)):
        got, _ = K.parse_status(f"REF: {ref}\nSTATUS: ACTIVE\nPRICE: {cell}\nRENEW: NO", [ref])
        assert got[ref]["price"] == want, cell


def test_each_status_query_is_unique_so_peek_cannot_read_an_older_one(store, tmp_path):
    # Red if: two queries with the same text → when the newest wasn't sent, peek reads last round's reply as this readback (platform answer re-asked)
    it = listed(store)
    muse, cards, clock, buyers, keepalive = mk(store, tmp_path)
    for _ in range(2):
        muse.q["idle-ka-"].append(status_reply(it["id"], assistant="NONE"))
        keepalive()
        clock.add(hours=24)
    a, b = [t for r, t in muse.said if r.startswith("idle-ka-")]
    assert a != b


def test_late_approval_card_and_other_items_sends_are_held_too(store, tmp_path):
    # Red if: the first reply times out and the approval pops up later → missed; with the first item's sheet up, the same round sends the second item's answer
    it = listed(store)
    other = listed(store, title="Sony WH-1000XM4 headphones")
    muse, cards, clock, buyers, _ = mk(store, tmp_path)
    for title in ("White Clip-On Desk Lamp Holder with Inline Switch", "Sony WH-1000XM4 headphones"):
        muse.q["idle-inbox-"].append(("succeeded", REAL.replace("White Clip-On Desk Lamp Holder with Inline Switch", title), "done"))
        buyers()
        clock.add(hours=3)
    muse.q["idle-ka-"].append(("succeeded", "\n---\n".join(status_reply(x["id"])[1] for x in (it, other)), "done"))
    muse.q["idle-asst-"].append(("succeeded", "", "timeout"))
    d = P.Deps(chat=muse.chat, peek=lambda sent, rid: {"found": False, "status": "approval"}, send_card=lambda c, k: "om_x",
               now=clock, push_photos=lambda it: None)
    out = K.tick(store, d, state_path=tmp_path / "k.json")
    assert len(muse.rids("idle-asst-")) == 1
    assert "approval_held" in [out.get(f"assistant:{x['id']}") for x in (it, other)]


def test_price_from_an_older_reading_without_exact_mark_is_not_written(store, tmp_path):
    # Red if: a price stored by the old lenient parsing (maybe cut from a field with a note) is written straight into the record
    it = listed(store)
    muse, cards, clock, buyers, keepalive = mk(store, tmp_path)
    cur = store.get(it["id"])
    old = {"status": {"state": "ACTIVE", "price": 9.0, "at": NOW.isoformat(), "asked": NOW.isoformat()}}
    store.transition(it["id"], "listed", expect="listed", expect_rev=cur["rev"], draft={**cur["draft"], "keepalive": old})
    assert not K._price_step(store, store.get(it["id"]), None) and store.get(it["id"])["draft"]["price_cad"] == 15


def test_buyer_rules_and_relays_are_held_while_approval_card_is_up(store, tmp_path):
    # Red if: only conversation reads are blocked; standing rules / relayed Alex decisions earlier in the round still go to Muse with a sheet up
    it = listed(store)
    muse, cards, clock, buyers, keepalive = mk(store, tmp_path)
    _claimed(store, muse, clock, buyers, keepalive, it)
    B.ask(store, store.get(it["id"]), kind="concession", amount=12, summary="Buyer offers 12")
    a = B.Asks.of(store).list(f"t.item_id = '{it['id']}'")[-1]
    B.Asks.of(store).update(a, status="approved", relay={"state": "todo"})
    d = P.Deps(chat=muse.chat, peek=lambda sent, rid: {"found": False, "status": "approval"}, send_card=lambda c, k: "om_x",
               now=clock, push_photos=lambda it: None)
    n = len(muse.said)
    clock.add(hours=3)
    out = B.tick(store, d, state_path=tmp_path / "b2.json")     # new state file: the standing rules are due this round
    assert len(muse.said) == n and out["rules"] == "rules_held" and "held" in out["relay"]


def test_phone_is_not_touched_for_approval_check_when_buyers_have_nothing_to_send(store, tmp_path):
    # Red if: with rules unchanged and nothing to send, still peeks for a sheet every round (waking the phone every 15 min, at night too)
    it = listed(store)
    muse, cards, clock, buyers, keepalive = mk(store, tmp_path)
    buyers()                                                    # rules sent, Muse replied RULES OK
    clock.add(hours=3)                                          # past the conversation read interval, so the next one can read the platform question
    _claimed(store, muse, clock, buyers, keepalive, it)
    assert ka(store, it["id"])["assistant"]["pending"]["reply_status"] == "approval"
    peeks = []
    d = P.Deps(chat=muse.chat, peek=lambda sent, rid: peeks.append(rid) or {"found": False}, send_card=lambda c, k: "om_x",
               now=clock, push_photos=lambda it: None)
    clock.add(minutes=15)                                       # conversation read not due either
    B.tick(store, d, state_path=tmp_path / "b.json")
    assert peeks == []


AUTO = ("Hi Alex. We're unable to respond to messages right now. If you have a question about Facebook Marketplace, "
        "please visit our Help Center.")


def test_platform_bots_canned_auto_reply_is_dropped_silently(store, tmp_path):
    # Red if: the bot's canned reply after answering is pushed to Alex as an "其它" notice; or a human message containing it is swallowed
    listed(store)
    muse, cards, clock, buyers, _ = mk(store, tmp_path)
    reply = REAL.replace("It looks like you listed this item over 2 weeks ago. Have you sold this item?", AUTO)
    muse.q["idle-inbox-"].append(("succeeded", reply.replace("ACTION: OWNER confirm sold or not", "ACTION: NONE"), "done"))
    buyers()
    assert not [1 for k, _ in cards if k.startswith("idle-inbox:")]
    assert A.is_auto_reply({"buyer": "Facebook Marketplace Assistant", "said": AUTO})
    assert not A.is_auto_reply({"buyer": "Kim", "said": AUTO})
    assert not A.is_auto_reply({"buyer": "Facebook Marketplace Assistant", "said": AUTO + " Your listing was removed."})
