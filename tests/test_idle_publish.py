# -*- coding: utf-8 -*-
"""Marketplace publishing: owner approves -> push photos -> Muse reviews -> (owner decides on edits) -> Muse publishes -> read back and verify the link.
The DB is the throwaway PG from tests/pgtmp.py; Muse (chat / peek), photo push and card sending are all fake; never touches the phone or Feishu.
Expected card / reason fragments are Chinese by design (owner-facing text)."""
from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone

import pytest

from gideon.adapters import flowgraph as FG
from gideon.core.executor import BeforeEffectError
from gideon.dev import backlogdb as BD
from gideon.idle import draft as D
from gideon.idle import publish as P
from gideon.idle.store import Store

NOW = datetime(2026, 11, 11, 20, 0, tzinfo=timezone.utc)
LINK = "https://www.facebook.com/marketplace/item/1234567890/"


CP: list = []          # in-memory checkpoints shared within one test (one thread per publication, resumed across steps; production uses PG on the NAS)


class Fixes:
    """Fake fix ticket: orders = ticket contents created; setting status to done resumes sending."""

    def __init__(self):
        self.orders, self.status = [], {}

    def file(self, order):
        self.orders.append(order)
        gid = f"bl-{len(self.orders):08x}"
        self.status[gid] = "open"
        return gid


FIX: list = []


@pytest.fixture(autouse=True)
def checkpoints():
    CP[:] = [FG.memory_checkpointer()]
    FIX[:] = [Fixes()]
    yield CP[0]


@pytest.fixture
def store(pgdb):
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    return Store(c.pg("gideon_rw", name))


def approved(store, **over):
    it = store.add(name="Sony headphones", folder="/volume1/家/闲置/sony", floor_cad=150)
    store.transition(it["id"], "researched", research={})
    d = {"title": "Sony WH-1000XM4 headphones", "price_cad": 170, "floor_cad": 150, "category": "Headphones",
         "condition": "good", "description_en": "Works well, case included.", "images": ["a.jpg"], **over}
    store.transition(it["id"], "drafted", draft=d)
    return store.transition(it["id"], "approved", expect="drafted")


class Muse:
    """chat returns (status, reply, reply_status) from replies in order; peeks returns peek results in order.
    send_photos (the photo message) returns (status, result, message) from photo_replies in order, defaulting to succeeded with
    photos_seen = n once exhausted; photo sends go to photos, not said (said records text-only messages); order records both in sequence."""

    def __init__(self, replies=(), peeks=(), photo_replies=()):
        self.replies, self.peeks, self.photo_replies = list(replies), list(peeks), list(photo_replies)
        self.said, self.peeked, self.photos, self.order = [], [], [], []
        self.receipts = {}         # fake executor receipts: request_id -> status (after an interrupted photo send the old receipt is read first)

    def send_photos(self, text, album, n, rid):
        self.photos.append((rid, album, n, text))
        self.order.append(("photos", rid))
        out = self.photo_replies.pop(0) if self.photo_replies else \
            ("succeeded", {"reply": f"RECEIVED: {n}", "reply_status": "done", "photos_seen": n}, "ok")
        self.receipts[rid] = out[0]
        return out

    def chat(self, text, rid):
        self.said.append((rid, text))
        self.order.append(("chat", rid))
        st, reply, rs, *msg = self.replies.pop(0)          # 4th item = executor message (reason for failed)
        return st, ({"reply": reply, "reply_status": rs} if st == "succeeded" else {}), (msg or ["msg"])[0]

    def peek(self, sent, rid):
        self.peeked.append(sent)
        p = self.peeks.pop(0)
        if isinstance(p, Exception):
            raise p
        return p


def deps(muse, cards=None, photos=None, now=lambda: NOW, send=None):
    cards = [] if cards is None else cards

    def send_card(card, key):
        if send:
            return send(card, key)
        cards.append((key, card))
        return f"om_{len(cards)}"
    return P.Deps(chat=muse.chat, peek=muse.peek, send_card=send_card, now=now, send_photos=muse.send_photos,
                  push_photos=photos or (lambda it: {"album": f"Gideon-{it['id']}", "files": ["01.jpg"]}),
                  checkpoints=lambda flow: contextlib.nullcontext(CP[0]), receipt=lambda rid: muse.receipts.get(rid),
                  file_fix=FIX[0].file, fix_status=lambda gid: FIX[0].status[gid])


def pub(store, iid):
    return store.get(iid)["draft"].get("publish") or {}


def text_of(card):
    return str(card)


def ok_listing(title="Sony WH-1000XM4 headphones", price="170"):
    return f"Published. LINK: {LINK} TITLE: {title} PRICE: ${price} PHOTOS: 1"


# ---------- happy path ----------
def test_approved_card_with_old_pickup_needs_a_new_preview(store):
    # A config update must not silently add a street address the owner never saw on the old card to an already-approved listing.
    row = approved(store, pickup_en="Public-place pickup only.")
    assert "Public-place pickup only." in P.copy_of(row["draft"])["description"]
    reviewing = P.start(store, row)
    assert reviewing["draft"]["publish"]["stage"] == "repair"
    assert "取货句已过期" in reviewing["draft"]["publish"]["reason"]


@pytest.mark.parametrize("field", ["title", "description_en", "pickup_en"])
def test_public_copy_rejects_private_deal_pickup(store, field):
    # If the street address remains in the old draft's title, body or pickup line, publishing must not hand it to Muse.
    row = approved(store, **{field: "Pickup at 1234 Pine Road, Example City."})
    assert P.copy_problem(P.copy_of(row["draft"]), draft=row["draft"])
    muse = Muse()
    assert P.step(store, row["id"], deps(muse)) == "repair"
    assert not muse.said


def test_muse_ok_then_publish_reads_back_link_and_lists(store):
    # Fails if: not published after Muse says OK / listed without reading back the link / floor sent to Muse / publish instruction sent twice
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done"), ("succeeded", ok_listing(), "done")])
    cards = []
    assert P.step(store, it["id"], deps(m, cards)) == "done"
    row = store.get(it["id"])
    assert row["status"] == "listed" and pub(store, it["id"])["listing"]["url"] == LINK
    assert pub(store, it["id"])["mismatch"] == [] and len(m.said) == 2
    review, publish = m.said[0][1], m.said[1][1]
    assert "150" not in (review + publish).replace(it["id"], "") and "do NOT publish" in review and "once only" in publish   # strip the random item id before checking for the floor (the id may contain 150)
    assert "use the 1 photo(s) I just sent in this chat" in publish and all(" " <= c <= "~" for c in review + publish)
    assert "album" not in publish and "gallery" not in publish        # Muse is in the cloud and can't see the phone album (it replied CANNOT)
    assert [k for k, _ in m.order] == ["chat", "photos", "chat"] and m.photos[0][1:3] == ("Gideon-" + it["id"], 1)
    assert len(cards) == 1 and "已上架" in text_of(cards[0][1])
    assert P.step(store, it["id"], deps(m, cards)) == "done" and len(m.said) == 2 and len(cards) == 1


def test_muse_changes_go_to_alex_and_are_not_adopted_without_click(store):
    # Fails if: Muse's price / description edits are adopted without the owner; comparison card lacks original / edit; non-owner / stale cards can tap
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: CHANGES PRICE: 160 DESCRIPTION: Works great, with case. REASON: comps lower", "done")])
    cards = []
    assert P.step(store, it["id"], deps(m, cards)) == "await_alex"
    p = pub(store, it["id"])
    assert "final" not in p and p["review"]["proposal"] == {
        "price_cad": 160.0, "description": "Works great, with case. Pickup near Example Mall, Example City.",
    }
    t = text_of(cards[0][1])
    assert "C$170" in t and "C$160" in t and "Works great" in t and "pub_adopt" in t
    assert P.step(store, it["id"], deps(m, cards)) == "await_alex" and len(m.said) == 1 and len(cards) == 1
    v = {"idle": it["id"], "act": "pub_adopt", "pk": p["key"]}
    assert D.handle_action(store, v, is_owner=False)[0]["toast"]["type"] == "error"
    assert D.handle_action(store, {**v, "pk": "old"}, is_owner=True)[0]["toast"]["type"] == "info"
    resp, card = D.handle_action(store, v, is_owner=True)
    assert resp["toast"]["type"] == "success" and card
    assert pub(store, it["id"])["final"]["price_cad"] == 160.0
    assert D.handle_action(store, v, is_owner=True)[0]["toast"]["type"] == "info"      # repeat taps write nothing
    m.replies.append(("succeeded", ok_listing(price="160"), "done"))
    assert P.step(store, it["id"], deps(m, cards)) == "done"
    assert "PRICE: 160 CAD" in m.said[-1][1] and "with case" in m.said[-1][1]
    assert "Pickup near Example Mall, Example City." in m.said[-1][1]


def test_keep_original_publishes_original(store):
    # Fails if: tapping "use original" still publishes Muse's price
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: CHANGES PRICE: 140 REASON: x", "done")])
    cards = []
    P.step(store, it["id"], deps(m, cards))
    assert "低于底价" in text_of(cards[0][1])
    D.handle_action(store, {"idle": it["id"], "act": "pub_keep", "pk": pub(store, it["id"])["key"]}, is_owner=True)
    m.replies.append(("succeeded", ok_listing(), "done"))
    assert P.step(store, it["id"], deps(m, cards)) == "done" and "PRICE: 170 CAD" in m.said[-1][1]


def test_unparsable_review_goes_to_alex_not_published(store):
    # Fails if: a malformed Muse reply is treated as OK and published
    it = approved(store)
    m = Muse([("succeeded", "Looks good to me overall!", "done")])
    cards = []
    assert P.step(store, it["id"], deps(m, cards)) == "await_alex" and len(m.said) == 1
    assert pub(store, it["id"])["review"]["verdict"] == "unclear" and "pub_adopt" not in text_of(cards[0][1])


# ---------- publish outcome ----------
def test_publish_unknown_never_resends(store):
    # Fails if: after an unknown publish outcome, the next round asks again (duplicate listing)
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done"), ("unknown", "", "")])
    cards = []
    assert P.step(store, it["id"], deps(m, cards)) == "unknown"
    for _ in range(3):
        assert P.step(store, it["id"], deps(m, cards)) == "unknown"
    assert len(m.said) == 2 and "结果不明" in text_of(cards[-1][1]) and "pub_found" in text_of(cards[-1][1])
    resp, _ = D.handle_action(store, {"idle": it["id"], "act": "pub_found", "pk": pub(store, it["id"])["key"]}, is_owner=True)
    assert resp["toast"]["type"] == "success" and store.get(it["id"])["status"] == "listed"


def test_crash_after_marking_sent_is_unknown_not_resent(store):
    # Fails if: Muse is asked before persisting (crash in between -> resend next round), or stage=sent triggers a resend
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done")])

    def crash(text, rid):
        if rid.startswith("idle-pb-"):
            assert pub(store, it["id"])["stage"] == "sent"       # persisted before asking Muse
            raise KeyboardInterrupt
        return Muse.chat(m, text, rid)
    m.chat = crash
    with pytest.raises(KeyboardInterrupt):
        P.step(store, it["id"], deps(m))
    m2 = Muse()
    assert P.step(store, it["id"], deps(m2)) == "unknown" and not m2.said


def test_publish_failed_retries_with_new_request_id_then_repair(store):
    # Fails if: giving up after one failed send / retrying with the same request_id (executor replays the old result) / retrying forever
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done")] + [("failed", "", "")] * P.MAX_TRIES)
    cards = []
    stages = [P.step(store, it["id"], deps(m, cards)) for _ in range(P.MAX_TRIES)]
    rids = [r for r, _ in m.said if r.startswith("idle-pb-")]
    assert stages[:-1] == ["ready"] * (P.MAX_TRIES - 1) and stages[-1] == "repair"
    # Publish request not sent: next round resends the photos too (another item's photos may have entered the chat), new request_id each time
    assert len({r for r, *_ in m.photos}) == P.MAX_TRIES
    assert [k for k, _ in m.order[1:]] == ["photos", "chat"] * P.MAX_TRIES
    assert len(set(rids)) == P.MAX_TRIES and "我记了修复单" in text_of(cards[-1][1])


def test_muse_cannot_waits_for_repair_with_reason(store):
    # Fails if: waiting idly when Muse says it can't / no reason given
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done"), ("succeeded", "CANNOT: Facebook is not connected", "done")])
    cards = []
    assert P.step(store, it["id"], deps(m, cards)) == "repair"
    assert "Facebook is not connected" in pub(store, it["id"])["reason"] and "Facebook is not connected" in text_of(cards[-1][1])
    assert FIX[0].orders[-1]["auto"] is False and "手动发布" not in text_of(cards[-1][1])
    assert "Facebook is not connected" not in str(FIX[0].orders[-1])      # the other side's raw words ⛔ go into an auto-dispatched ticket


def test_approval_then_peek_reads_link_and_flags_mismatch(store):
    # Fails if: no reminder while waiting for owner approval; read-back price differing from the draft not flagged; peek before the next round
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done"), ("succeeded", "Ready to publish, waiting for your approval.", "approval")],
             peeks=[{"found": True, "status": "done", "reply": ok_listing(price="175")}])
    cards = []
    assert P.step(store, it["id"], deps(m, cards)) == "await_link" and not m.peeked
    assert "发布审批要你看一眼" in text_of(cards[-1][1])
    assert P.step(store, it["id"], deps(m, cards)) == "done"
    p = pub(store, it["id"])
    assert store.get(it["id"])["status"] == "listed" and any("价格不一致" in b for b in p["mismatch"])
    assert "不一致" in text_of(cards[-1][1])


def test_peek_polling_backs_off_and_times_out_to_unknown(store):
    # Fails if: the phone is woken every round (48 times in 12 hours); still waiting / resending after 24 hours
    it = approved(store)
    nothing = {"found": True, "status": "done", "reply": "Still waiting for approval."}
    m = Muse([("succeeded", "VERDICT: OK", "done"), ("succeeded", "Working on it", "done")],
             peeks=[nothing] * 10 + [BeforeEffectError("打卡")])
    clock = [NOW]
    dp = deps(m, now=lambda: clock[0])
    P.step(store, it["id"], dp)
    for i in range(P.FAST_POLLS):
        clock[0] += timedelta(minutes=15)
        assert P.step(store, it["id"], dp) == "await_link"
    n = len(m.peeked)
    clock[0] += timedelta(minutes=15)
    P.step(store, it["id"], dp)
    assert len(m.peeked) == n                          # no look within an hour
    clock[0] = NOW + P.WAIT_MAX + timedelta(minutes=1)
    assert P.step(store, it["id"], dp) == "unknown" and len([r for r, _ in m.said if r.startswith("idle-pb-")]) == 1


# ---------- can't hand to Muse ----------
def test_no_photos_or_non_ascii_waits_for_repair_without_bothering_muse(store):
    # Fails if: Muse asked to publish without photos / Chinese copy given to adb input text
    a = approved(store)
    m = Muse()
    cards = []

    def none(it):
        raise P.NoPhotos("目录里没有图")
    assert P.step(store, a["id"], deps(m, cards, photos=none)) == "repair" and not m.said
    assert "至少要 1 张" in pub(store, a["id"])["reason"] and "没有可用的图" in text_of(cards[-1][1])
    b = approved(store, title="索尼耳机")
    assert P.step(store, b["id"], deps(m, cards)) == "repair" and not m.said


def test_card_send_failure_keeps_notice_and_retries(store):
    # Fails if: an unsent card counts as sent (the owner never sees the comparison card)
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: CHANGES PRICE: 160", "done")])
    P.step(store, it["id"], deps(m, send=lambda c, k: ""))
    assert pub(store, it["id"])["notice"]
    cards = []
    P.step(store, it["id"], deps(m, cards))
    assert len(cards) == 1 and not pub(store, it["id"])["notice"] and len(m.said) == 1


# ---------- pure functions ----------
def test_fields_and_check_listing():
    # Fails if: markdown asterisks / lowercase keys not recognized; title case differences count as mismatch; listed without a link
    f = P.fields("**VERDICT:** changes\nTitle: New title\nprice: $1,200.00 CAD")
    assert f == {"VERDICT": "changes", "TITLE": "New title", "PRICE": "$1,200.00 CAD"}
    assert P.price_of(f["PRICE"]) == 1200.0
    final = {"title": "Lamp", "price_cad": 20}
    assert P.check_listing("TITLE: Lamp PRICE: 20", final) == (None, [])
    lst, bad = P.check_listing(f"LINK: {LINK}?ref=x TITLE: lamp. PRICE: 20", final)
    assert lst["item_id"] == "1234567890" and bad == []
    assert P.check_listing(f"LINK: {LINK}", final)[1] == ["Muse 没回标题,核对不了", "Muse 没回价格,核对不了"]


def test_classify_review_flags_private_info_in_muse_edit():
    # Fails if: a Muse edit adding an address can be adopted with one tap
    orig = {"title": "Lamp", "price_cad": 20, "description": "Nice lamp."}
    v, prop, probs = P.classify_review("VERDICT: CHANGES DESCRIPTION: Pick up at 1234 Main Street.", orig)
    assert v == "changes" and probs and "隐私闸" in probs[0]
    assert P.classify_review("VERDICT: OK", orig) == ("ok", {}, [])
    assert P.ascii_text("Café — “nice”") == 'Cafe - "nice"' and P.ascii_text("索尼") is None


def test_muse_edit_with_pickup_punctuation_does_not_repeat_pickup():
    # When Muse drops the period of the pickup line, the current landmark still appears only once.
    draft = {"title": "Lamp", "price_cad": 20, "description_en": "A lamp."}
    orig = P.copy_of(draft)
    reply = "VERDICT: CHANGES DESCRIPTION: Works well. Pickup near Example Mall, Example City"
    verdict, prop, problems = P.classify_review(reply, orig, draft=draft)
    assert verdict == "changes" and not problems
    assert prop["description"] == "Works well. Pickup near Example Mall, Example City."


def test_prompts_have_no_angle_brackets():
    # Fails if: angle brackets remain in prompts / copy (the Meta AI app swallows <…> from bubbles, so peek can't find our message)
    c = {"title": "Lamp <new>", "price_cad": 20, "description": "x", "category": "c", "condition": "u"}
    assert "<" not in P.review_prompt("idle-0a1b2c3d", c) + P.publish_prompt("idle-0a1b2c3d", c, 1) \
        + P.photos_prompt("idle-0a1b2c3d", 1)


# ---------- review regressions (round 1) ----------
def test_stale_read_never_overwrites_newer_decision(store):
    # Fails if: _save / buttons don't carry rev and a stale whole-draft write overwrites a fresh one (sent written back to ready -> duplicate publish)
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: CHANGES PRICE: 160", "done")])
    P.step(store, it["id"], deps(m, []))
    old = store.get(it["id"])
    p = pub(store, it["id"])
    D.handle_action(store, {"idle": it["id"], "act": "pub_keep", "pk": p["key"]}, is_owner=True)   # the owner tapped first
    with pytest.raises(P.Conflict):
        P._save(store, old, "reviewing", {**p, "stage": "manual"})
    assert pub(store, it["id"])["stage"] == "ready"


def test_unmatched_reply_link_is_not_trusted(store):
    # Fails if: links on screen are trusted although muse.chat can't find our message (unmatched; could be an old listing's)
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done"), ("succeeded", ok_listing(), "unmatched")])
    assert P.step(store, it["id"], deps(m, [])) == "await_link" and store.get(it["id"])["status"] == "publishing"


def test_late_approval_seen_by_peek_tells_alex_once(store):
    # Fails if: an approval appearing only in later polling doesn't alert the owner (waits until timeout) / alerts every round
    it = approved(store)
    wait = {"found": True, "status": "approval", "reply": "Please approve."}
    m = Muse([("succeeded", "VERDICT: OK", "done"), ("succeeded", "Working on it", "done")], peeks=[wait, wait])
    cards = []
    P.step(store, it["id"], deps(m, cards))
    P.step(store, it["id"], deps(m, cards))
    P.step(store, it["id"], deps(m, cards))
    assert sum("发布审批要你看一眼" in text_of(c) for _, c in cards) == 1


def test_one_cent_price_change_needs_alex():
    # Fails if: a price difference under 0.5 CAD counts as unchanged (bypassing owner confirmation / listing mismatch alerts)
    orig = {"title": "Lamp", "price_cad": 20, "description": "Nice lamp."}
    assert P.classify_review("VERDICT: CHANGES PRICE: 19.99", orig)[1] == {"price_cad": 19.99}
    assert P.check_listing(f"LINK: {LINK} TITLE: Lamp PRICE: 20.01", {"title": "Lamp", "price_cad": 20})[1]


class FakeAdb:
    def __init__(self, leftover=()):
        self.files, self.cmds = set(leftover), []

    def ok(self):
        return True

    def _run(self, *args):
        if args[0] == "push":
            self.files.add(args[2].rsplit("/", 1)[1])
        return 0, ""

    def shell(self, cmd):
        self.cmds.append(cmd)
        if cmd.startswith("rm -rf"):
            self.files.clear()
        return "\n".join(sorted(self.files)) if cmd.startswith("ls") else ""


def test_push_photos_clears_old_album_and_reads_back_exact_set(monkeypatch, tmp_path):
    # Fails if: a re-push doesn't clear old images (count / extensions changed, old images sent along by Muse)
    from gideon.connectors import musechat as MC
    adb = FakeAdb(leftover={"03.png"})
    monkeypatch.setattr(MC, "checkin_busy", lambda now: "")
    monkeypatch.setattr(MC, "DeviceLock", lambda: _NoLock())
    monkeypatch.setattr(MC, "AdbPhone", lambda ctx: type("X", (), {"a": adb})())

    def fetch(folder, names, dest, limit=10):
        out = []
        for n in names:
            (dest / n).write_bytes(b"x")
            out.append(str(dest / n))
        return out
    ctx = type("C", (), {"now": staticmethod(lambda: NOW)})()
    got = P.push_photos({"id": "idle-0a1b2c3d", "folder": "/volume1/家/闲置/x", "draft": {"images": ["a.jpg", "b.jpg"]}},
                        ctx, fetch=fetch)
    assert got["files"] == ["01.jpg", "02.jpg"] and adb.files == {"01.jpg", "02.jpg"}
    assert any("content delete" in c for c in adb.cmds)


class _NoLock:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


def test_incomplete_review_reply_never_offers_adopt(store):
    # Fails if: edits in an incomplete / unattributable review reply (timeout, unmatched) can still be adopted with one tap
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: CHANGES PRICE: 160", "unmatched")])
    cards = []
    assert P.step(store, it["id"], deps(m, cards)) == "await_alex"
    assert "pub_adopt" not in text_of(cards[-1][1]) and pub(store, it["id"])["review"]["proposal"] == {}


def test_reapproval_uses_fresh_request_ids(store):
    # Fails if: after re-approval following edits, review / publish request_ids equal last round's (executor replays old receipts or rejects)
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: CHANGES PRICE: 160", "done")])
    P.step(store, it["id"], deps(m, []))
    row = store.get(it["id"])
    store.transition(it["id"], "revising", expect="reviewing")
    store.transition(it["id"], "drafted", draft=row["draft"])
    store.transition(it["id"], "approved", expect="drafted")
    m.replies.append(("succeeded", "VERDICT: CHANGES PRICE: 160", "done"))
    P.step(store, it["id"], deps(m, []))
    assert len({r for r, _ in m.said}) == 2


# ---------- phone unavailable not counted / missing price checked first / unsent card blocks progress ----------
def test_phone_busy_is_not_counted_and_round_stops(store):
    # Fails if: photos are pushed during check-in / while held, or that counts as a failure; MAX_TRIES burned within one round -> manual
    from gideon.connectors import musechat as MC
    it = approved(store)
    calls = []

    def push(i):
        calls.append(1)
        raise BeforeEffectError("adb push 失败")
    dp = deps(Muse(), photos=push)
    busy = P.Deps(**{**dp.__dict__, "busy": lambda now: "豌豆打卡"})
    for _ in range(P.MAX_TRIES + 2):                 # check-in window: several rounds without touching the phone, not counted
        assert P.step(store, it["id"], busy) == "photos"
    assert not calls and pub(store, it["id"])["tries"] == 0

    def locked(i):
        raise MC.PhoneBusy("device.lock 被占")
    for _ in range(P.MAX_TRIES + 2):                 # held discovered only while pushing (race): likewise not counted
        assert P.step(store, it["id"], deps(Muse(), photos=locked)) == "photos"
    assert pub(store, it["id"])["tries"] == 0
    for n in range(1, P.MAX_TRIES):                  # real failure: one attempt per round
        assert P.step(store, it["id"], dp) == "photos"
        assert len(calls) == n and pub(store, it["id"])["tries"] == n
    assert P.step(store, it["id"], dp) == "repair"


def test_review_send_failure_tries_once_per_round(store):
    # Fails if: after a failed review message it is resent within the same round, burning all tries
    it = approved(store)
    m = Muse([("failed", "", "")] * P.MAX_TRIES)
    assert P.step(store, it["id"], deps(m)) == "review" and len(m.said) == 1
    assert P.step(store, it["id"], deps(m)) == "review" and len(m.said) == 2


def test_busy_phone_skips_publish_and_peek(store):
    # Fails if: Muse is asked to publish / peeked while the phone is held
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: CHANGES PRICE: 160", "done"), ("succeeded", "Working on it", "done")],
             peeks=[{"found": True, "status": "done", "reply": ok_listing()}])
    assert P.step(store, it["id"], deps(m)) == "await_alex"
    P.handle_action(store, {"idle": it["id"], "act": "pub_keep", "pk": pub(store, it["id"])["key"]}, is_owner=True)
    dp = deps(m)
    busy = P.Deps(**{**dp.__dict__, "busy": lambda now: "打卡"})
    assert P.step(store, it["id"], busy) == "ready" and len(m.said) == 1      # publish not requested
    assert P.step(store, it["id"], dp) == "await_link" and len(m.said) == 2
    assert P.step(store, it["id"], busy) == "await_link" and not m.peeked     # no peek
    assert P.step(store, it["id"], dp) == "done"


def test_no_price_waits_for_repair_before_reviewing(store):
    # Fails if: a priceless draft persisted to reviewing/photos crashes on float(None) while building the card and gets stuck; the fix ticket doesn't mention the missing price
    it = approved(store, price_cad=None)
    m, cards = Muse(), []
    assert P.step(store, it["id"], deps(m, cards)) == "repair" and not m.said
    row = store.get(it["id"])
    assert row["status"] == "reviewing" and "没有价格" in pub(store, it["id"])["reason"] and len(cards) == 1
    assert row["rev"] == it["rev"] + 3               # approved -> reviewing/repair + record the fix ticket id + clear the sent card; persisting photos first would add one


def test_legacy_stuck_no_price_record_is_rescued(store):
    # Fails if: priceless records already persisted as reviewing/photos by old logic still push photos / review on rerun (_listing crashes)
    it = approved(store, price_cad=None)
    p = {"stage": "photos", "tries": 0, "seq": 0, "orig": P.copy_of(it["draft"]), "key": f"{it['id']}-{it['rev']}"}
    store.transition(it["id"], "reviewing", expect="approved", draft={**it["draft"], "publish": p})
    m, cards = Muse(), []
    pushed = []
    assert P.step(store, it["id"], deps(m, cards, photos=lambda i: pushed.append(1))) == "repair"
    assert not pushed and not m.said and "没有价格" in pub(store, it["id"])["reason"]


def test_unsent_notice_blocks_progress_until_delivered(store):
    # Fails if: the flow advances although the "awaiting your approval" card wasn't sent (the listed card later replaces it and the reminder is lost)
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done"), ("succeeded", "Waiting for your approval.", "approval")],
             peeks=[{"found": True, "status": "done", "reply": ok_listing()}])
    assert P.step(store, it["id"], deps(m, send=lambda c, k: "")) == "await_link"   # review OK -> request publish -> await approval
    assert "审批要你看一眼" in text_of(pub(store, it["id"])["notice"]["card"])
    for _ in range(3):                               # card still unsendable: no peek, no progress
        assert P.step(store, it["id"], deps(m, send=lambda c, k: "")) == "await_link"
    assert not m.peeked and "审批要你看一眼" in text_of(pub(store, it["id"])["notice"]["card"])
    cards = []
    assert P.step(store, it["id"], deps(m, cards)) == "done"
    assert "审批要你看一眼" in text_of(cards[0][1]) and "已上架" in text_of(cards[1][1])


def test_busy_race_after_precheck_is_not_counted(store):
    # Fails if: a phone grabbed after the pre-check (executor turns PhoneBusy into failed) still counts -> wrongly manual after a few rounds; or request_id not changed (old failed replayed);
    # conversely real failures not counted (infinite retries)
    from gideon.connectors import musechat as MC
    it = approved(store)
    busy_msg = str(MC.PhoneBusy("手机正被打卡 / 别的流程占用(device.lock)"))
    m = Muse([("failed", "", "", busy_msg)] * (P.MAX_TRIES + 1) + [("failed", "", "", "输入框读回对不上")])
    for _ in range(P.MAX_TRIES + 1):
        assert P.step(store, it["id"], deps(m)) == "review"
    assert pub(store, it["id"])["tries"] == 0 and len({r for r, _ in m.said}) == P.MAX_TRIES + 1
    P.step(store, it["id"], deps(m))
    assert pub(store, it["id"])["tries"] == 1


def test_busy_phone_does_not_block_link_timeout(store):
    # Fails if: with the phone held indefinitely await_link waits forever and doesn't hand over after 24 hours
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done"), ("succeeded", "Working on it", "done")])
    dp = deps(m)
    assert P.step(store, it["id"], dp) == "await_link"
    late = P.Deps(**{**dp.__dict__, "busy": lambda now: "打卡", "now": lambda: NOW + P.WAIT_MAX + timedelta(minutes=1)})
    assert P.step(store, it["id"], late) == "unknown" and not m.peeked


def test_publish_busy_race_is_not_counted(store):
    # Fails if: a phone grabbed during the publish request (failed with the PhoneBusy tag) still counts -> wrongly manual after a few rounds
    from gideon.connectors import musechat as MC
    it = approved(store)
    busy_msg = str(MC.PhoneBusy("豌豆打卡阶段 1 时段前后不动手机"))
    m = Muse([("succeeded", "VERDICT: CHANGES PRICE: 160", "done")] + [("failed", "", "", busy_msg)] * (P.MAX_TRIES + 1))
    assert P.step(store, it["id"], deps(m)) == "await_alex"
    P.handle_action(store, {"idle": it["id"], "act": "pub_keep", "pk": pub(store, it["id"])["key"]}, is_owner=True)
    for _ in range(P.MAX_TRIES + 1):
        assert P.step(store, it["id"], deps(m)) == "ready"
    assert pub(store, it["id"])["tries"] == 0


# ---------- send photos to Muse as chat attachments first; request publish after reading back N ----------
def two_photos(it):
    return {"album": f"Gideon-{it['id']}", "files": ["01.jpg", "02.jpg"]}


def test_photos_sent_as_attachments_before_publish(store):
    # Fails if: no photos sent before requesting publish (Muse can't see the album -> CANNOT) / photo send lacks album / count / request_id without this key+seq;
    # the publish instruction still mentions the album / doesn't say "the N images just sent"
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done"), ("succeeded", ok_listing().replace("PHOTOS: 1", "PHOTOS: 2"), "done")])
    assert P.step(store, it["id"], deps(m, [], photos=two_photos)) == "done"
    p = pub(store, it["id"])
    (rid, album, n, text), = m.photos
    assert rid == f"idle-ph-{p['key']}-{p['seq']}" and album == f"Gideon-{it['id']}" and n == 2
    assert text == P.photos_prompt(it["id"], 2) and "do NOT publish" in text and all(" " <= c <= "~" for c in text)
    assert m.order[1][0] == "photos" and m.order[2] == ("chat", p["rid"])     # review -> photos -> publish request
    assert "use the 2 photo(s) I just sent in this chat" in m.said[-1][1]
    assert p["photos_seen"] == 2 and p["photos_rid"] == rid and p["mismatch"] == []


def test_photo_send_failed_retries_new_request_id_once_per_round(store):
    # Fails if: after a failed photo send it's retried in the same round / with the same request_id (executor replays failed) / uncounted infinite retries / publish requested without photos sent
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done")], photo_replies=[("failed", {}, "附件没读回")] * P.MAX_TRIES)
    cards = []
    stages = [P.step(store, it["id"], deps(m, cards)) for _ in range(P.MAX_TRIES)]
    assert stages == ["ready"] * (P.MAX_TRIES - 1) + ["repair"]
    assert len({r for r, *_ in m.photos}) == P.MAX_TRIES and len(m.said) == 1          # publish never requested
    assert "把图发给 Muse" in pub(store, it["id"])["reason"] and "我记了修复单" in text_of(cards[-1][1])


def test_photo_send_busy_race_is_not_counted(store):
    # Fails if: a phone grabbed during the photo send (failed with the PhoneBusy tag) still counts -> wrongly manual after a few rounds
    from gideon.connectors import musechat as MC
    it = approved(store)
    busy = str(MC.PhoneBusy("手机正被打卡 / 别的流程占用(device.lock)"))
    m = Muse([("succeeded", "VERDICT: OK", "done")], photo_replies=[("failed", {}, busy)] * (P.MAX_TRIES + 1))
    for _ in range(P.MAX_TRIES + 1):
        assert P.step(store, it["id"], deps(m)) == "ready"
    assert pub(store, it["id"])["tries"] == 0 and len({r for r, *_ in m.photos}) == P.MAX_TRIES + 1 and len(m.said) == 1


@pytest.mark.parametrize("reply", [("unknown", {}, "发出后没读回"),
                                   ("succeeded", {"reply": "RECEIVED: 1", "reply_status": "done", "photos_seen": 1}, "ok"),
                                   ("succeeded", {"reply": "RECEIVED: 2", "reply_status": "done"}, "ok"),
                                   # 2 images in the bubble, but Muse says it got 1 / sees no attachment / no receipt / reply not attributable to this message
                                   ("succeeded", {"reply": "RECEIVED: 1", "reply_status": "done", "photos_seen": 2}, "ok"),
                                   ("succeeded", {"reply": "CANNOT: I can't see any attachment. RECEIVED: 2",
                                                  "reply_status": "done", "photos_seen": 2}, "ok"),
                                   ("succeeded", {"reply": "Got them!", "reply_status": "done", "photos_seen": 2}, "ok"),
                                   ("succeeded", {"reply": "RECEIVED: 2", "reply_status": "unmatched", "photos_seen": 2}, "ok"),
                                   ("succeeded", {"reply": "I have not received 2 photos.", "reply_status": "done",
                                                  "photos_seen": 2}, "ok")])
def test_photo_send_unclear_waits_for_repair_never_resent(store, reply):
    # Fails if: unknown photo result / read-back count != pushed count / no read-back still requests publish, or photos are sent again next round (duplicated in the chat)
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done")], photo_replies=[reply])
    cards = []
    assert P.step(store, it["id"], deps(m, cards, photos=two_photos)) == "repair"
    for _ in range(3):
        assert P.step(store, it["id"], deps(m, cards, photos=two_photos)) == "repair"
    assert len(m.photos) == 1 and len(m.said) == 1 and store.get(it["id"])["status"] == "reviewing"
    assert "发图" in pub(store, it["id"])["reason"] and "我记了修复单" in text_of(cards[-1][1])


def test_busy_phone_skips_photo_send(store):
    # Fails if: photos are sent while the phone is in a check-in window / held
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: CHANGES PRICE: 160", "done"), ("succeeded", ok_listing(), "done")])
    assert P.step(store, it["id"], deps(m)) == "await_alex"
    P.handle_action(store, {"idle": it["id"], "act": "pub_keep", "pk": pub(store, it["id"])["key"]}, is_owner=True)
    dp = deps(m)
    assert P.step(store, it["id"], P.Deps(**{**dp.__dict__, "busy": lambda now: "打卡"})) == "ready" and not m.photos
    assert P.step(store, it["id"], dp) == "done" and len(m.photos) == 1


def test_bad_copy_waits_for_repair_before_sending_photos(store):
    # Fails if: photos are sent first although the final copy can't be sent (non-ASCII), leaving orphan images in the chat
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: CHANGES PRICE: 160", "done")])
    P.step(store, it["id"], deps(m))
    row = store.get(it["id"])
    p = pub(store, it["id"])
    bad = {**p, "stage": "ready", "final": {**p["orig"], "title": "索尼耳机"}}
    store.transition(it["id"], "reviewing", expect_rev=row["rev"], draft={**row["draft"], "publish": bad})
    assert P.step(store, it["id"], deps(m)) == "repair" and not m.photos and len(m.said) == 1
    assert "英文以外" in pub(store, it["id"])["reason"]


def test_publish_without_photo_dep_never_publishes(store):
    # Fails if: the real Deps lack send_photos and photo sending is skipped before publishing (Muse replies CANNOT again)
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done")])
    dp = P.Deps(**{**deps(m).__dict__, "send_photos": None})
    assert P.tick(store, dp)[it["id"]] == "error:RuntimeError"
    assert len(m.said) == 1 and pub(store, it["id"])["stage"] == "ready"


def test_real_deps_send_photos_via_muse_chat_with_album(monkeypatch):
    # Fails if: real photo sending bypasses executor muse.chat / omits album, photos (a real run omitted params -> unknown)
    from gideon.idle import cli as C
    from gideon.core import executor as E
    calls = []

    class Out:
        status, message, receipt = "succeeded", "ok", type("R", (), {"result": {"photos_seen": 2}})()

    class Ex:
        def __init__(self, *a):
            pass

        def execute(self, cap, params, **kw):
            calls.append((cap, params, kw["request_id"]))
            return Out()
    monkeypatch.setattr(E, "Executor", Ex)
    monkeypatch.setattr("gideon.config.load", lambda: None)
    monkeypatch.setattr("gideon.core.store.Store", lambda: None)
    d = C.publish_deps(True)
    assert d.send_photos("hi", "Gideon-idle-0a1b2c3d", 2, "idle-ph-k-0") == ("succeeded", {"photos_seen": 2}, "ok")
    assert calls == [("muse.chat", {"text": "hi", "album": "Gideon-idle-0a1b2c3d", "photos": 2}, "idle-ph-k-0")]


def test_muse_receipt_without_colon_is_accepted(store):
    # Fails if: Muse's actual reply "RECEIVED 1 PHOTO" (no colon) isn't recognized and every run goes manual
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done"), ("succeeded", ok_listing(), "done")],
             photo_replies=[("succeeded", {"reply": "RECEIVED 1 PHOTO", "reply_status": "done", "photos_seen": 1}, "ok")])
    assert P.step(store, it["id"], deps(m)) == "done"


def test_stale_photos_sent_resends_photos_before_publish(store):
    # Fails if: after photos were sent but publishing wasn't requested (interrupted), next round asks "use the images I just sent" — another item's images may have entered the chat and the wrong ones get listed;
    # or photos are resent with the old request_id (executor replays the old receipt, no real send) / it counts as a failure
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done")])

    def crash(text, rid):
        if rid.startswith("idle-pb-"):
            raise KeyboardInterrupt
        return Muse.chat(m, text, rid)
    m.chat = crash
    store_pub = {}

    def interrupted_publish(store_, it_, pub_, deps_):     # interrupted after sending photos, before requesting publish
        store_pub.update(pub(store, it["id"]))
        raise KeyboardInterrupt
    real = P._publish
    P._publish = interrupted_publish
    try:
        with pytest.raises(KeyboardInterrupt):
            P.step(store, it["id"], deps(m))
    finally:
        P._publish = real
    assert store_pub["stage"] == "photos_sent" and len(m.photos) == 1
    m2 = Muse([("succeeded", ok_listing(), "done")])
    assert P.step(store, it["id"], deps(m2)) == "done"
    assert [k for k, _ in m2.order] == ["photos", "chat"] and m2.photos[0][0] != m.photos[0][0]
    assert pub(store, it["id"])["tries"] == 0


def test_tick_does_not_step_newly_approved_item_twice(store):
    # Fails if: an approved item persisted as reviewing this round is advanced again from the reviewing list, using two tries in one round
    it = approved(store)
    m = Muse([("failed", "", "", "输入框读回对不上"), ("failed", "", "", "输入框读回对不上")])
    assert P.tick(store, deps(m)) == {it["id"]: "review"}
    assert len(m.said) == 1 and pub(store, it["id"])["tries"] == 1


def test_crash_after_photo_send_never_trusts_replayed_receipt(store):
    # Fails if: interrupted after the photo call but before persisting the result, and next round reuses the request_id — the executor replays the old succeeded receipt and "use the images I just sent" goes out without a real send;
    # or the interruption counts as a failure
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done")])
    real = m.send_photos

    def crash(text, album, n, rid):
        real(text, album, n, rid)
        raise KeyboardInterrupt
    m.send_photos = crash
    with pytest.raises(KeyboardInterrupt):
        P.step(store, it["id"], deps(m))
    first = m.photos[0][0]
    assert pub(store, it["id"])["photos_rid"] == first        # the id was recorded before calling
    m2 = Muse([("succeeded", ok_listing(), "done")])
    assert P.step(store, it["id"], deps(m2)) == "done"
    assert m2.photos[0][0] != first and pub(store, it["id"])["tries"] == 0


def test_one_item_publishes_at_a_time(store):
    # Fails if: photos for the next item are sent while the previous still awaits the owner's Allow in the app (picker refuses and wastes tries / interleaved images and instructions misattribute "just sent")
    a = approved(store)
    b = approved(store)
    ma = Muse([("succeeded", "VERDICT: OK", "done"), ("succeeded", "Waiting for your approval.", "approval")],
              peeks=[{"found": True, "status": "done", "reply": ok_listing()}])
    assert P.step(store, a["id"], deps(ma)) == "await_link"
    mb = Muse([("succeeded", "VERDICT: OK", "done"), ("succeeded", ok_listing(), "done")])
    for _ in range(P.MAX_TRIES + 1):
        assert P.step(store, b["id"], deps(mb)) == "ready"
    assert not mb.photos and pub(store, b["id"])["tries"] == 0
    assert P.step(store, a["id"], deps(ma)) == "done"
    assert P.step(store, b["id"], deps(mb)) == "done" and len(mb.photos) == 1


# ---------- Gideon verifies and taps the publish approval sheet itself ----------

class Approver:
    """Fake deps.approve: returns (status, result, message) from outs in order; records each call's expectations and request_id."""

    def __init__(self, *outs):
        self.outs, self.calls = list(outs), []

    def __call__(self, expect, rid):
        self.calls.append((rid, dict(expect)))
        o = self.outs.pop(0)
        if isinstance(o, Exception):
            raise o
        return o


def ok(decision, *reasons):
    return "succeeded", {"decision": decision, "reasons": list(reasons), "card": {}}, ""


WAITING_APPROVAL = [("succeeded", "VERDICT: OK", "done"), ("succeeded", "Waiting for your approval.", "approval")]


def with_approve(m, cards, ap, **kw):
    d = deps(m, cards, **kw)
    d.approve = ap
    return d


def test_matching_card_is_allowed_by_gideon_without_card_to_alex(store):
    # Fails if: while Muse awaits approval the owner still gets a card to tap on the phone (they already approved the preview); expectations aren't the final draft (title / price / description / photo count)
    it = approved(store)
    m = Muse(list(WAITING_APPROVAL), peeks=[{"found": True, "status": "done", "reply": ok_listing()}])
    ap, cards = Approver(ok("allow")), []
    assert P.step(store, it["id"], with_approve(m, cards, ap)) == "await_link"
    assert not cards and pub(store, it["id"])["approve"]["state"] == "allowed"
    rid, exp = ap.calls[0]
    assert "mismatch" not in exp                    # triggered by the publish message itself: mismatch may tap deny
    assert rid.startswith("idle-ap-") and exp["kind"] == "publish" and exp["title"] == "Sony WH-1000XM4 headphones"
    assert exp["price"] == "170" and exp["photos"] == 1 and exp["description"].startswith("Works well, case included.")
    assert exp["category"] == "Headphones" and exp["condition"] == "good" and exp["ref"] == it["id"]
    assert P.step(store, it["id"], with_approve(m, cards, ap)) == "done" and "已上架" in text_of(cards[-1][1])


def test_mismatched_card_is_denied_and_alex_told_why(store):
    # Fails if: allow tapped despite a mismatch / deny tapped without telling the owner what mismatched / still waiting for a link
    it = approved(store)
    m = Muse(list(WAITING_APPROVAL))
    ap, cards = Approver(ok("deny", "价格:审批单「175 CAD」≠ 定稿 C$170")), []
    assert P.step(store, it["id"], with_approve(m, cards, ap)) == "repair"
    t = pub(store, it["id"])["reason"]
    assert "对不上" in t and "175 CAD" in t and "拒绝" in t and pub(store, it["id"])["approve"]["state"] == "denied"
    assert "发布审批单和定稿对不上" in text_of(cards[-1][1])


def test_unrecognized_card_asks_alex_once_with_reason(store):
    # Fails if: an unrecognized sheet isn't reported to the owner (waits until timeout) / card every round / card still says "won't tap for you"
    it = approved(store)
    wait = {"found": True, "status": "approval", "reply": ""}
    m = Muse(list(WAITING_APPROVAL), peeks=[wait, wait])
    ap, cards = Approver(ok("skip", "认不出审批单要做什么")), []
    for _ in range(3):
        P.step(store, it["id"], with_approve(m, cards, ap))
    asks = [c for _, c in cards if "发布审批要你看一眼" in text_of(c)]
    assert len(asks) == 1 and "认不出审批单要做什么" in text_of(asks[0]) and "不替你点" not in text_of(asks[0])
    assert len(ap.calls) == 1


def test_busy_phone_retries_click_next_round_without_peek(store):
    # Fails if: gives up when the phone is busy (owner must tap again) / counts it / wakes the phone for an extra peek before retrying
    from gideon.connectors import musechat as MC
    it = approved(store)
    m = Muse(list(WAITING_APPROVAL))
    busy = str(MC.PhoneBusy("device.lock"))
    ap, cards = Approver(("failed", {}, busy), ok("allow")), []
    assert P.step(store, it["id"], with_approve(m, cards, ap)) == "await_link"
    assert pub(store, it["id"])["approve"] == {**pub(store, it["id"])["approve"], "state": "todo", "n": 0}
    assert P.step(store, it["id"], with_approve(m, cards, ap)) == "await_link"
    assert not m.peeked and pub(store, it["id"])["approve"]["state"] == "allowed" and not cards
    assert ap.calls[0][0] != ap.calls[1][0]     # new id: the same id would be replayed by the executor as that failed receipt


def test_real_failures_are_counted_then_alex_asked(store):
    # Fails if: explicit executor failed / capability not enabled (rejected) retries forever; or is treated as unknown
    it = approved(store)
    m = Muse(list(WAITING_APPROVAL), peeks=[{"found": True, "status": "approval", "reply": ""}] * 5)
    ap, cards = Approver(*[("failed", {}, "adb offline")] * (P.APPROVE_TRIES - 1) + [("rejected", {}, "disabled")]), []
    for _ in range(P.APPROVE_TRIES + 2):
        P.step(store, it["id"], with_approve(m, cards, ap))
    rids = [r for r, _ in ap.calls]
    assert len(rids) == P.APPROVE_TRIES == len(set(rids))
    assert sum("发布审批要你看一眼" in text_of(c) for _, c in cards) == 1 and "连续" in text_of(cards[-1][1])


def test_unknown_click_or_crash_never_clicks_again(store):
    # Fails if: after an unknown tap / crash mid-tap, the next round taps again (a second "create" may duplicate the listing)
    it = approved(store)
    m = Muse(list(WAITING_APPROVAL), peeks=[{"found": True, "status": "approval", "reply": ""}])
    ap, cards = Approver(("unknown", {}, "读回未确认")), []
    P.step(store, it["id"], with_approve(m, cards, ap))
    P.step(store, it["id"], with_approve(m, cards, ap))
    assert len(ap.calls) == 1 and pub(store, it["id"])["approve"]["state"] == "unknown"
    assert "不会再点" in text_of(cards[-1][1])


def test_crash_mid_click_is_unknown_and_not_clicked_again(store):
    # Fails if: tapped before persisting (no trace after a crash) / crash mid-tap followed by another tap next round
    b = approved(store)
    mb = Muse(list(WAITING_APPROVAL))
    crash = Approver(RuntimeError("killed"))
    with pytest.raises(RuntimeError):
        P.step(store, b["id"], with_approve(mb, [], crash))
    assert pub(store, b["id"])["approve"]["state"] == "sent"   # persisted before tapping
    again, cards_b = Approver(ok("allow")), []
    P.step(store, b["id"], with_approve(mb, cards_b, again))
    assert not again.calls and pub(store, b["id"])["approve"]["state"] == "unknown" and "进程中断" in text_of(cards_b[-1][1])


def test_retry_after_unclicked_sheet_never_denies(store):
    # Red if: the last tap failed, the screen may now show another create form, and the retry still treats it as its own (taps deny on mismatch)
    it = approved(store)
    ap = Approver(("failed", {}, "adb 断了"), ok("skip", "标题对不上"))
    cards = []
    d = with_approve(Muse(WAITING_APPROVAL), cards, ap)
    for _ in range(2):
        P.step(store, it["id"], d)
    assert len(ap.calls) == 2 and "mismatch" not in ap.calls[0][1] and ap.calls[1][1]["mismatch"] == "skip"
    assert "不一定是这次发布的" in text_of(cards[-1][1]) and "(不一致点拒绝)" not in text_of(cards[-1][1])


@pytest.mark.parametrize("answers,steps", [
    ([("failed", {}, "adb 断了")] * 3, 4),                                      # retries used up
    ([("failed", {}, "adb 断了"), ("unknown", {}, "点了没读回")], 2),           # outcome unknown after a retry
])
def test_allow_card_after_retry_never_tells_to_deny(store, answers, steps):
    # retried = the screen may show another form: red if the cards on these paths still tell him "(不一致点拒绝)"
    it = approved(store)
    ap, cards = Approver(*answers), []
    d = with_approve(Muse(WAITING_APPROVAL), cards, ap)
    for _ in range(steps):
        P.step(store, it["id"], d)
    t = text_of(cards[-1][1])
    assert "不一定是这次发布的" in t and "(不一致点拒绝)" not in t


def test_sheet_covering_chat_is_still_handled(store):
    # Fails if: when the sheet covers the chat and peek can't find our message (found=False), nothing happens -> nobody taps and the owner doesn't know
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done"), ("succeeded", "", "unmatched")],
             peeks=[{"found": False, "status": "approval", "reply": "", "approvals": ["允许", "拒绝"]}])
    ap, cards = Approver(ok("allow")), []
    P.step(store, it["id"], with_approve(m, cards, ap))
    assert not ap.calls
    P.step(store, it["id"], with_approve(m, cards, ap))
    assert len(ap.calls) == 1 and pub(store, it["id"])["approve"]["state"] == "allowed" and not cards
    assert ap.calls[0][1]["mismatch"] == "skip"     # can't tell whether it came from this message: never tap deny on mismatch


def test_second_create_card_after_allow_is_not_clicked(store):
    # Fails if: after one allow, another "create" sheet from Muse is tapped too -> possible duplicate listing
    it = approved(store)
    m = Muse(list(WAITING_APPROVAL), peeks=[{"found": True, "status": "approval", "reply": ""}])
    ap, cards = Approver(ok("allow"), ok("allow")), []
    P.step(store, it["id"], with_approve(m, cards, ap))
    P.step(store, it["id"], with_approve(m, cards, ap))
    assert len(ap.calls) == 1 and "已经替这次发布点过一次允许" in text_of(cards[-1][1])
    t = text_of(cards[-1][1])                       # never tell the owner "allow if it matches" (doing so would duplicate the listing)
    assert "可能重复上架" in t and "拒绝" in t and "一致再点允许" not in t



def test_card_gone_before_click_means_next_card_goes_to_alex(store):
    # Fails if: the sheet was already gone when tapping (maybe the owner tapped), then another "create" sheet is auto-allowed -> duplicate listing
    it = approved(store)
    m = Muse(list(WAITING_APPROVAL), peeks=[{"found": True, "status": "approval", "reply": ""}])
    ap, cards = Approver(ok("none"), ok("allow")), []
    P.step(store, it["id"], with_approve(m, cards, ap))
    assert pub(store, it["id"])["approve"]["state"] == "none" and not cards
    P.step(store, it["id"], with_approve(m, cards, ap))
    assert len(ap.calls) == 1 and "可能你点过了" in text_of(cards[-1][1])


# ---------- submitted to FB review (in_review) ----------
LAMP_REVIEW = ("LINK: \nTITLE: Sony WH-1000XM4 headphones\nPRICE: 170 CAD\nPHOTOS: 1\n"
               "Status: submitted for Marketplace review — not yet visible to buyers until it passes.")


def in_review(store, m, cards, clock):
    """Publish reply says "submitted for review, empty LINK" -> in_review (shared first half)."""
    it = approved(store)
    m.replies[:0] = [("succeeded", "VERDICT: OK", "done"), ("succeeded", LAMP_REVIEW, "done")]
    assert P.step(store, it["id"], deps(m, cards, now=lambda: clock[0])) == "in_review"
    return it


def status_asks(m):
    return [(r, t) for r, t in m.said if r.startswith("idle-st-")]


def test_review_state_reads_lamp_reply_and_ignores_hypotheticals():
    # Fails if: "submitted for Marketplace review" isn't recognized / "if it is rejected" counts as rejected / STATUS: REJECTED missed
    assert P.review_state(LAMP_REVIEW) == "review"
    assert P.review_state("STATUS: IN_REVIEW LINK: none") == "review"
    assert P.review_state("STATUS: REJECTED REASON: Item looks like a recalled product") == "rejected"
    assert P.review_state("The listing was rejected by Facebook.") == "rejected"
    assert P.review_state("It is under review; if it is rejected I will tell you.") == "review"
    assert P.review_state("Working on it") == "" and P.review_state("") == ""
    # Negations / future tense don't count
    assert P.review_state("STATUS: not rejected, still under review") == "review"
    assert P.review_state("STATUS: not approved yet") == ""
    assert P.review_state("It hasn't been rejected, it is pending review.") == "review"
    assert P.review_state("It is not yet submitted for review.") == ""
    assert P.review_state("It will be submitted for review once you approve.") == ""
    assert P.review_state("STATUS: LIVE LINK: x") == "live"
    assert P.review_state("CANNOT: I couldn't verify whether it was rejected") == ""   # round 2


def test_submitted_for_review_tells_alex_then_asks_status_until_link(store):
    # Fails if: empty LINK + submitted for review stays in await_link and becomes unknown after 24 hours; an "awaiting approval" card is sent;
    # the publish instruction is resent during review; asked more often than hourly; a read link isn't verified / no listed card
    clock, m, cards = [NOW], Muse(), []
    it = in_review(store, m, cards, clock)
    p = pub(store, it["id"])
    assert store.get(it["id"])["status"] == "publishing" and p["review_at"] == NOW.isoformat()
    assert len(cards) == 1 and "已提交 Facebook 审核" in text_of(cards[0][1]) and "允许" not in text_of(cards[0][1])
    assert P.step(store, it["id"], deps(m, cards, now=lambda: clock[0])) == "in_review" and not status_asks(m)   # just submitted: wait one interval first
    clock[0] = NOW + P.REVIEW_GAP + timedelta(minutes=1)
    m.replies.append(("succeeded", "STATUS: IN_REVIEW LINK: TITLE: Sony WH-1000XM4 headphones PRICE: 170", "done"))
    assert P.step(store, it["id"], deps(m, cards, now=lambda: clock[0])) == "in_review"
    assert P.step(store, it["id"], deps(m, cards, now=lambda: clock[0])) == "in_review" and len(status_asks(m)) == 1   # no second ask within an hour
    clock[0] += P.REVIEW_GAP + timedelta(minutes=1)
    m.replies.append(("succeeded", "STATUS: LIVE " + ok_listing().removeprefix("Published. "), "done"))
    assert P.step(store, it["id"], deps(m, cards, now=lambda: clock[0])) == "done"
    asks = status_asks(m)
    assert [r for r, _ in asks] == [f"idle-st-{p['key']}-0", f"idle-st-{p['key']}-1"]
    assert all("do NOT publish it again" in t and it["id"] in t and "150" not in t.replace(it["id"], "") for _, t in asks)
    assert sum("once only" in t for _, t in m.said) == 1 and not m.peeked       # never resend the publish instruction, never peek during review
    p = pub(store, it["id"])
    assert store.get(it["id"])["status"] == "listed" and p["listing"]["url"] == LINK and p["mismatch"] == []
    assert len(cards) == 2 and "已上架" in text_of(cards[-1][1]) and LINK in text_of(cards[-1][1])


def test_await_link_peek_that_reads_review_moves_to_in_review(store):
    # Fails if: in await_link after the publish request, peek reads "submitted for review" but it stays in await_link -> unknown after 24 hours
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done"), ("succeeded", "Working on it", "done")],
             peeks=[{"found": True, "status": "done", "reply": LAMP_REVIEW}])
    cards = []
    assert P.step(store, it["id"], deps(m, cards)) == "await_link"
    assert P.step(store, it["id"], deps(m, cards)) == "in_review" and "已提交 Facebook 审核" in text_of(cards[-1][1])


def test_will_submit_after_approval_is_not_in_review(store):
    # Fails if: Muse still awaiting approval ("will submit after approval") counts as submitted -> approval not handled, idle wait for 48 hours
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done"),
              ("succeeded", "Once you approve, it will be submitted for Marketplace review.", "approval")])
    cards = []
    assert P.step(store, it["id"], deps(m, cards)) == "await_link"
    assert not any("已提交 Facebook 审核" in text_of(c) for _, c in cards)


def test_review_rejected_waits_with_plain_reason(store):
    # Fails if: a rejected FB review keeps being polled until 48 hours / Elsa's line gives no reason
    clock, m, cards = [NOW], Muse(), []
    it = in_review(store, m, cards, clock)
    clock[0] = NOW + P.REVIEW_GAP + timedelta(minutes=1)
    m.replies.append(("succeeded", "STATUS: REJECTED LINK: REASON: Listing violates commerce policy on electrical items.", "done"))
    assert P.step(store, it["id"], deps(m, cards, now=lambda: clock[0])) == "repair"
    t = text_of(cards[-1][1])
    assert "Facebook 审核没通过" in t and "commerce policy" in t


@pytest.mark.parametrize("reply", [("failed", "", "", "phone busy"), ("unknown", "", ""),
                                   ("succeeded", "CANNOT: I can't see the listing status", "done"),
                                   ("succeeded", "STATUS: LIVE " + ok_listing().removeprefix("Published. "), "unmatched")])
def test_status_ask_trouble_keeps_waiting_never_manual(store, reply):
    # Fails if: a failed / unknown status question / Muse saying it can't check goes manual (a late approval would duplicate the listing) or resends; links in unattributable replies are trusted
    clock, m, cards = [NOW], Muse(peeks=[{"found": False}]), []   # for an unmatched reply, the next round peeks first and only asks anew if not found
    it = in_review(store, m, cards, clock)
    clock[0] = NOW + P.REVIEW_GAP + timedelta(minutes=1)
    m.replies.append(reply)
    assert P.step(store, it["id"], deps(m, cards, now=lambda: clock[0])) == "in_review"
    clock[0] += P.REVIEW_GAP + timedelta(minutes=1)
    m.replies.append(("succeeded", "STATUS: IN_REVIEW", "done"))
    assert P.step(store, it["id"], deps(m, cards, now=lambda: clock[0])) == "in_review"
    rids = [r for r, _ in status_asks(m)]
    assert len(rids) == 2 and len(set(rids)) == 2 and len(cards) == 1      # new id per question; no extra cards
    assert sum("once only" in t for _, t in m.said) == 1


def test_review_timeout_goes_unknown_even_if_phone_busy(store):
    # Fails if: review never passes / phone always held and it waits forever without handing over to Alex at 48 hours; or goes to repair-and-resend (possible duplicate)
    clock, m, cards = [NOW], Muse(), []
    it = in_review(store, m, cards, clock)
    late = P.Deps(**{**deps(m, cards).__dict__, "busy": lambda now: "打卡",
                     "now": lambda: NOW + P.REVIEW_MAX + timedelta(minutes=1)})
    assert P.step(store, it["id"], late) == "unknown" and not status_asks(m)
    t = text_of(cards[-1][1])
    assert "48 小时" in t and "pub_found" in t and "Your listings" in t


@pytest.mark.parametrize("reply", ["STATUS: IN_REVIEW LINK: " + LINK + " TITLE: Sony WH-1000XM4 headphones PRICE: 170 PHOTOS: 1",
                                   "CANNOT: I only see your other listing " + LINK,
                                   "STATUS: IN_REVIEW REASON: compare " + LINK,
                                   "STATUS: DRAFT LINK: " + LINK + " TITLE: Sony WH-1000XM4 headphones PRICE: 170 PHOTOS: 1"])
def test_link_while_still_in_review_is_not_listed(store, reply):
    # Fails if: preview links during review / other listing links mentioned in CANNOT / links outside the LINK field count as listed
    clock, m, cards = [NOW], Muse(), []
    it = in_review(store, m, cards, clock)
    clock[0] = NOW + P.REVIEW_GAP + timedelta(minutes=1)
    m.replies.append(("succeeded", reply, "done"))
    assert P.step(store, it["id"], deps(m, cards, now=lambda: clock[0])) == "in_review"
    assert store.get(it["id"])["status"] == "publishing" and len(cards) == 1


def test_status_ask_waits_while_other_item_awaits_publish_reply(store):
    # Fails if: a status question is inserted into the chat while another item is in await_link -> its peek can't read a late publish reply
    clock, m, cards = [NOW], Muse(), []
    it = in_review(store, m, cards, clock)
    other = approved(store)
    m.replies[:0] = [("succeeded", "VERDICT: OK", "done"), ("succeeded", "Working on it", "done")]
    assert P.step(store, other["id"], deps(m, cards, now=lambda: clock[0])) == "await_link"
    clock[0] = NOW + P.REVIEW_GAP + timedelta(minutes=1)
    assert P.step(store, it["id"], deps(m, cards, now=lambda: clock[0])) == "in_review" and not status_asks(m)


def test_status_ask_approval_tells_alex_once_never_clicks(store):
    # Fails if: an approval sheet popping up for a mere status check is dropped and polled until timeout without telling the owner; or a card every time
    # From the second round peek that reply first: sheet still there -> don't ask anew; after MAX_TRIES looks clear it, ask again in the same round once the gap passed, no second card
    clock, m, cards = [NOW], Muse(peeks=[{"found": True, "status": "approval", "reply": ""}] * P.MAX_TRIES), []
    it = in_review(store, m, cards, clock)
    for _ in range(1 + P.MAX_TRIES):
        clock[0] += P.REVIEW_GAP + timedelta(minutes=1)
        m.replies.append(("succeeded", "I need your approval to check Marketplace.", "approval"))
        assert P.step(store, it["id"], deps(m, cards, now=lambda: clock[0])) == "in_review"
    assert len(status_asks(m)) == 2 and len(m.peeked) == P.MAX_TRIES
    assert len(cards) == 2 and "查审核状态时要批准" in text_of(cards[-1][1])


def test_status_live_takes_link_from_link_field_only(store):
    # Fails if: another listing's link mentioned earlier in the text is stored as this result (check_listing took the first link in the text)
    clock, m, cards = [NOW], Muse(), []
    it = in_review(store, m, cards, clock)
    clock[0] = NOW + P.REVIEW_GAP + timedelta(minutes=1)
    other = "https://www.facebook.com/marketplace/item/999/"
    m.replies.append(("succeeded", f"Unlike {other} this one passed. STATUS: LIVE LINK: {LINK} TITLE: Sony WH-1000XM4 headphones "
                                   "PRICE: 170 PHOTOS: 1", "done"))
    assert P.step(store, it["id"], deps(m, cards, now=lambda: clock[0])) == "done"
    assert pub(store, it["id"])["listing"]["url"] == LINK


def test_first_reply_with_link_but_in_review_waits_for_live(store):
    # Fails if: a publish reply with a link that says still in review is recorded as listed and polling stops (buyers can't see it yet)
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done"),
              ("succeeded", f"LINK: {LINK} TITLE: Sony WH-1000XM4 headphones PRICE: 170 PHOTOS: 1 STATUS: IN_REVIEW", "done")])
    cards = []
    assert P.step(store, it["id"], deps(m, cards)) == "in_review" and store.get(it["id"])["status"] == "publishing"


def test_saved_review_reply_moves_to_in_review_without_peek(store):
    # Fails if (observed): await_link's last_reply already said "submitted for review", but after the chat scrolled away peek keeps returning found=False,
    # so it never reaches in_review (unknown after 24 hours)
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done"), ("succeeded", "Working on it", "done")])
    cards = []
    assert P.step(store, it["id"], deps(m, cards)) == "await_link"
    row = store.get(it["id"])
    p = {**row["draft"]["publish"], "last_reply": LAMP_REVIEW}       # the message saved by old code (not recognized as in review)
    store.transition(it["id"], "publishing", expect="publishing", expect_rev=row["rev"], draft={**row["draft"], "publish": p})
    assert P.step(store, it["id"], deps(m, cards)) == "in_review" and not m.peeked
    assert "已提交 Facebook 审核" in text_of(cards[-1][1])


def test_item_id_builds_link_when_app_hides_url(store):
    # Fails if (observed): the Meta AI app turns links into preview cards, leaving LINK: empty with only ITEM_ID -> without ITEM_ID it never reaches listed;
    # the prompt doesn't ask for ITEM_ID; non-numeric / too-short ITEM_IDs still produce links
    clock, m, cards = [NOW], Muse(), []
    it = in_review(store, m, cards, clock)
    clock[0] = NOW + P.REVIEW_GAP + timedelta(minutes=1)
    m.replies.append(("succeeded", "STATUS: LIVE\nLINK: \nITEM_ID: none yet\nTITLE: Sony WH-1000XM4 headphones\nPRICE: 170 CAD\nPHOTOS: 1", "done"))
    assert P.step(store, it["id"], deps(m, cards, now=lambda: clock[0])) == "in_review"
    clock[0] += P.REVIEW_GAP + timedelta(minutes=1)
    m.replies.append(("succeeded", "STATUS: LIVE\nLINK: \nITEM_ID: 1000000000000001\nTITLE: Sony WH-1000XM4 headphones\n"
                                   "PRICE: 170 CAD\nPHOTOS: 1\nREASON:", "done"))
    assert P.step(store, it["id"], deps(m, cards, now=lambda: clock[0])) == "done"
    url = "https://www.facebook.com/marketplace/item/1000000000000001/"
    assert pub(store, it["id"])["listing"]["url"] == url and url in text_of(cards[-1][1])
    assert all("ITEM_ID" in t for r, t in m.said if r.startswith(("idle-st-", "idle-pb-")))
    assert P.check_listing("LINK: ITEM_ID: 12345", {"title": "x", "price_cad": 1})[0] is None
