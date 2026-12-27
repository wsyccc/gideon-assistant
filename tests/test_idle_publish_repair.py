# -*- coding: utf-8 -*-
"""Consignment publish fails → needs repair + repair ticket + resume once fixed (doc docs/design/idle-publish-repair.md).
The DB is a throwaway PG, checkpoints are in memory; Muse / photo push / cards are all fake, the backlog is file mode in a temp dir."""
from __future__ import annotations

import re

import pytest

from gideon.adapters import flowgraph as FG
from gideon.connectors import museapprove as A
from gideon.dev import backlog as B
from gideon.dev import backlogdb as BD
from gideon.idle import draft as D
from gideon.idle import publish as P
from gideon.idle import publishrepair as R
from gideon.idle.store import Store

from .test_idle_publish import CP, FIX, Fixes, Muse, approved, deps, ok_listing, pub, text_of

OK = ("succeeded", "VERDICT: OK", "done")
PHOTO_FAIL = [("failed", {}, "点「添加」后读回 3 个附件,不是 4 个")] * P.MAX_TRIES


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


def buttons(card):
    return [a for e in card["elements"] if e.get("tag") == "action" for a in e["actions"]]


def until_repair(store, it, d):
    for _ in range(P.MAX_TRIES):
        stage = P.step(store, it["id"], d)
    assert stage == "repair"


def pushes():
    """Fake push_photos that counts pushes."""
    seen = []

    def push(it):
        seen.append(it["id"])
        return {"album": f"Gideon-{it['id']}", "files": ["01.jpg"]}
    return seen, push


def done(n=0):
    FIX[0].status[f"bl-{n + 1:08x}"] = "done"


def test_limit_waits_for_repair_with_one_line_and_one_ticket(store):
    # Red if: at the retry limit a manual-publish card (with buttons) is still sent / a ticket and that line every round / the ticket lacks the failure reason
    it = approved(store)
    m, cards = Muse([OK], photo_replies=list(PHOTO_FAIL)), []
    d = deps(m, cards)
    until_repair(store, it, d)
    for _ in range(3):
        assert P.step(store, it["id"], d) == "repair"
    assert store.get(it["id"])["status"] == "reviewing" and len(m.photos) == P.MAX_TRIES
    assert len(cards) == 1 and len(FIX[0].orders) == 1
    card = cards[0][1]
    assert not buttons(card) and "手动发布" not in text_of(card) and "bl-00000001" in text_of(card)
    assert "修好会自动接着发,你不用做什么" in text_of(card)
    order = FIX[0].orders[0]
    assert order["auto"] and "读回 3 个附件" in order["notes"] and it["id"] in order["notes"]
    assert it["name"] not in str(order)      # photo / model-chosen names ⛔ must not enter the auto-dispatched ticket


def test_fix_done_resumes_from_breakpoint_without_redoing_photos_or_review(store):
    # Red if: resumes before the ticket is done / not after / resume pushes photos or reviews again / reuses the old request_id (the executor replays the old failure) /
    # the publish instruction is word-for-word the previous one (peek matches the old bubble)
    it = approved(store)
    seen, push = pushes()
    m, cards = Muse([OK], photo_replies=list(PHOTO_FAIL)), []
    d = deps(m, cards, photos=push)
    until_repair(store, it, d)
    old = {rid for rid, *_ in m.photos}
    for status in ("open", "doing", "blocked", "dropped"):
        FIX[0].status["bl-00000001"] = status
        assert P.step(store, it["id"], d) == "repair" and len(m.photos) == P.MAX_TRIES
    done()
    m.replies.append(("succeeded", ok_listing(), "done"))
    assert P.step(store, it["id"], d) == "done"
    assert store.get(it["id"])["status"] == "listed" and len(seen) == 1
    assert [r for r, _ in m.said if r.startswith("idle-rv-")] == [m.said[0][0]] and len(m.photos) == P.MAX_TRIES + 1
    assert m.photos[-1][0] not in old and "resend 1" in m.said[-1][1]
    assert "已上架" in text_of(cards[-1][1])


def test_tick_resumes_parked_thread_after_fix_done(store):
    # Red if: a thread parked in a checkpoint is never woken because the DB did not change, the timer does not resume although the ticket is done
    it = approved(store)
    m = Muse([OK], photo_replies=list(PHOTO_FAIL))
    until_repair(store, it, deps(m))
    assert P.tick(store, deps(m)) == {it["id"]: "repair"}
    done()
    m.replies.append(("succeeded", ok_listing(), "done"))
    assert P.tick(store, deps(m)) == {it["id"]: "done"}


def test_unreadable_ticket_status_keeps_waiting(store):
    # Red if: resumes as done when the ticket status cannot be read from the backlog
    it = approved(store)
    m = Muse([OK], photo_replies=list(PHOTO_FAIL))
    until_repair(store, it, deps(m))

    def boom(gid):
        raise RuntimeError("DB unreachable")
    d = P.Deps(**{**deps(m).__dict__, "fix_status": boom})
    assert P.step(store, it["id"], d) == "repair" and len(m.photos) == P.MAX_TRIES


def test_ticket_not_filed_retries_next_round_before_telling_alex(store):
    # Red if: lost when ticket creation fails (the item hangs forever unnoticed) / the line is sent before there is a ticket id
    it = approved(store)
    m, cards = Muse([OK], photo_replies=list(PHOTO_FAIL)), []

    def boom(order):
        raise RuntimeError("backlog DB unreachable")
    broken = P.Deps(**{**deps(m, cards).__dict__, "file_fix": boom})
    until_repair(store, it, broken)
    assert not cards and not pub(store, it["id"])["repair"].get("gid")
    assert P.step(store, it["id"], deps(m, cards)) == "repair"
    assert len(cards) == 1 and pub(store, it["id"])["repair"]["gid"] == "bl-00000001"


def test_repeated_failure_after_fixes_stops_auto_dispatch(store):
    # Red if: "done but not fixed" creates and auto-dispatches tickets without limit
    it = approved(store)
    m, cards = Muse([OK], photo_replies=PHOTO_FAIL * R.REPAIR_AUTO_MAX), []
    d = deps(m, cards)
    for n in range(R.REPAIR_AUTO_MAX):
        until_repair(store, it, d)
        done(n)
    assert [o["auto"] for o in FIX[0].orders] == [True] * (R.REPAIR_AUTO_MAX - 1) + [False]
    assert "等人看" in text_of(cards[-1][1]) and len(cards) == R.REPAIR_AUTO_MAX


def test_rejected_by_facebook_is_not_auto_dispatched(store):
    # Red if: a review-rejection ticket is auto-dispatched and resent unchanged after done; the line gives no reason
    it = approved(store)
    m, cards = Muse([OK, ("succeeded", "STATUS: REJECTED REASON: electrical items", "done")]), []
    assert P.step(store, it["id"], deps(m, cards)) == "repair"
    assert FIX[0].orders[0]["auto"] is False and it["id"] in FIX[0].orders[0]["title"]
    assert "不会自己发" in text_of(cards[-1][1]) and "electrical items" in text_of(cards[-1][1])


def test_real_filing_merges_same_failure_into_one_ticket(store, tmp_path):
    # Red if: repeated failures create a ticket each / the ticket lacks the idle-publish card or auto dispatch
    bl = B.Backlog(tmp_path)
    items = [approved(store), approved(store)]
    d_of = lambda m: P.Deps(**{**deps(m).__dict__, "file_fix": lambda o: R.file_fix(o, bl),
                               "fix_status": lambda gid: R.fix_status(gid, bl)})
    for it in items:
        until_repair(store, it, d_of(Muse([OK], photo_replies=list(PHOTO_FAIL))))
    gids = {pub(store, it["id"])["repair"]["gid"] for it in items}
    assert len(gids) == 1 and len(bl.items()) == 1
    one = bl.items()[0]
    assert one.auto and one.cards == ["idle-publish"] and one.kind == "bug" and all(i["id"] in one.notes + str(one.log) for i in items)
    bl.transition(one.id, "start")
    merged = "".join(f"追加:{m}(同一处修好)" for m in re.findall(r"查重指纹 (\w{8})", str(one.log)))
    bl.transition(one.id, "done", "tests/test_x.py;实测:server 上真跑发图读回四张;" + merged)
    m = Muse([("succeeded", ok_listing(), "done")])
    assert P.step(store, items[0]["id"], d_of(m)) == "done"


def test_risky_reason_is_filed_but_not_auto_dispatched(tmp_path):
    # Red if: a ticket whose cause needs login authorization is auto-dispatched
    bl = B.Backlog(tmp_path)
    o = {"title": "代卖发布待修:Muse 说发不了", "auto": True, "source": "代卖待修 idle-1", "acceptance": ["修掉"],
         "notes": "原因:Muse 要重新登录授权 Facebook"}
    assert bl.get(R.file_fix(o, bl)).auto is False


def test_write_that_did_not_reach_the_db_is_not_recorded(tmp_path):
    # Red if: a ticket that only reached the local outbox counts as created (the ticket id is invisible elsewhere)
    bl = B.Backlog(tmp_path)
    bl.read_back = lambda gid: None
    o = {"title": "代卖发布待修:x", "auto": True, "source": "代卖待修 idle-1", "acceptance": ["修掉"], "notes": "x"}
    try:
        R.file_fix(o, bl)
    except RuntimeError as e:
        assert "not in the DB yet" in str(e)
    else:
        raise AssertionError("counted as created without read-back")


# ---------- old manual-publish records ----------
def legacy(store, reason="把图发给 Muse连续 4 次没成:读回 3 个附件", **extra):
    it = approved(store)
    c = P.copy_of(it["draft"])
    p = {"stage": "manual", "tries": 4, "seq": 4, "key": f"{it['id']}-{it['rev']}", "orig": c, "final": c,
         "album": f"Gideon-{it['id']}", "photos": 1, "reason": reason, "notice": None,
         "photos_rid": f"idle-ph-{it['id']}-{it['rev']}-3",
         "sent_cards": [{"key": f"idle-pub:{it['id']}:manual:k", "message_id": "om_old"},
                        {"key": f"idle-pub:{it['id']}:in_review:k", "message_id": "om_other"}], **extra}
    return store.transition(it["id"], "reviewing", expect="approved", draft={**it["draft"], "publish": p})


def with_update(m, cards, updated, **kw):
    return P.Deps(**{**deps(m, cards, **kw).__dict__, "update_card": lambda mid, card: updated.append((mid, card))})


def test_legacy_manual_item_is_voided_and_resumed(store):
    # Red if: old manual items stay parked / old card buttons remain / resume re-pushes photos or re-reviews / other cards get replaced too
    it = legacy(store)
    seen, push = pushes()
    m, cards, updated = Muse([("succeeded", ok_listing(), "done")]), [], []
    assert P.step(store, it["id"], with_update(m, cards, updated, photos=push)) == "done"
    assert not seen and len(m.photos) == 1 and len(m.said) == 1 and m.said[0][0].startswith("idle-pb-")
    assert m.photos[0][0].endswith("-5")
    assert [mid for mid, _ in updated] == ["om_old"] and not buttons(updated[0][1]) and "已作废" in text_of(updated[0][1])
    assert store.get(it["id"])["status"] == "listed" and not pub(store, it["id"]).get("retire")


def test_legacy_manual_that_may_be_published_is_only_checked(store):
    # Red if: an old record that may or may not have been sent (Alex chose to post it / publish was asked) is resent automatically
    for reason, extra in (("Alex 选择自己发", {}), ("Muse 发不了:x。请到 Your listings 看", {}),
                          ("Muse 发不了:x", {"sent_text": "please publish"})):
        it = legacy(store, reason, **extra)
        m, cards, updated = Muse(), [], []
        assert P.step(store, it["id"], with_update(m, cards, updated)) == "unknown"
        assert not m.said and not m.photos and "pub_found" in text_of(cards[-1][1]) and len(updated) == 1
        assert "先核对" in text_of(updated[0][1])


def test_old_card_update_failure_retries_but_gives_up(store):
    # Red if: a failed old-card update blocks resuming, or retries forever
    it = legacy(store, "Alex 选择自己发")
    tried = []

    def boom(mid, card):
        tried.append(mid)
        raise RuntimeError("past the editable window")
    d = P.Deps(**{**deps(Muse()).__dict__, "update_card": boom})
    for _ in range(P.MAX_TRIES + 3):
        P.step(store, it["id"], d)
        row = store.get(it["id"])     # the thread is not woken while the DB is unchanged; bump rev each round to force another run
        store.transition(it["id"], row["status"], expect_rev=row["rev"], draft=row["draft"])
    assert len(tried) == P.MAX_TRIES and not pub(store, it["id"]).get("retire")


def test_old_manual_buttons_never_mark_listed(store):
    # Red if: when the card update fails, tapping the old card's "I have published" records an unsent item as listed; "I'll post it myself" parks it as manual again
    it = legacy(store)
    row = store.get(it["id"])
    for stage in ("manual", "repair", "unknown", "await_alex"):
        p = {**row["draft"]["publish"], "stage": stage}
        row = store.transition(it["id"], "reviewing", expect_rev=row["rev"], draft={**row["draft"], "publish": p})
        for act in ("pub_listed", "pub_manual"):
            resp, card = D.handle_action(store, {"idle": it["id"], "act": act, "pk": p["key"]}, is_owner=True)
            assert resp["toast"]["type"] == "info" and "作废" in resp["toast"]["content"] and card is None
        assert store.get(it["id"])["rev"] == row["rev"]
    resp, _ = D.handle_action(store, {"idle": it["id"], "act": "pub_found", "pk": p["key"]}, is_owner=True)
    assert store.get(it["id"])["status"] == "reviewing"      # only the result-unknown card is honoured


def test_missing_album_resume_repushes_but_keeps_final(store):
    # Red if: after the photo re-push the finalized listing is sent for review again
    it = legacy(store)
    row = store.get(it["id"])
    p = {**row["draft"]["publish"], "stage": "ready", "album": ""}
    store.transition(it["id"], "reviewing", expect_rev=row["rev"], draft={**row["draft"], "publish": p})
    m = Muse()
    assert P.step(store, it["id"], deps(m)) == "repair" and pub(store, it["id"])["repair"]["from"] == "photos"
    done()
    seen, push = pushes()
    m.replies.append(("succeeded", ok_listing(), "done"))
    assert P.step(store, it["id"], deps(m, photos=push)) == "done"
    assert len(seen) == 1 and [r for r, _ in m.said if r.startswith("idle-rv-")] == []


def test_empty_gate_note_never_heals(store):
    # Red if: when code checks give an empty string (no photo problem, not stated as unsent) it leaks into model self-healing and resends the publish instruction
    it = approved(store)
    m = Muse([OK, ("succeeded", "CANNOT: Facebook is not connected", "done")])

    def model(task, chain=()):
        raise AssertionError("⛔ should not ask the model")
    d = P.Deps(**{**deps(m).__dict__, "agent": model})
    assert P.step(store, it["id"], d) == "repair" and len(m.said) == 2 and len(m.photos) == 1
    assert FIX[0].orders[0]["auto"] is False and it["id"] in FIX[0].orders[0]["title"]    # not stated as unsent: ⛔ no automatic resume


def test_changed_draft_is_not_published_without_new_consent(store):
    # Red if: the draft price changed while waiting for repair and the resume publishes the new draft (never approved)
    it = approved(store)
    m = Muse([("unknown", "", "")])
    assert P.step(store, it["id"], deps(m)) == "repair"
    row = store.get(it["id"])
    store.transition(it["id"], "reviewing", expect_rev=row["rev"], draft={**row["draft"], "price_cad": 1})
    done()
    m.replies += [OK, ("succeeded", ok_listing(), "done")]
    assert P.step(store, it["id"], deps(m)) == "done"
    assert "PRICE: 170 CAD" in m.said[-1][1]


def test_resume_waits_until_the_one_line_is_delivered(store):
    # Red if: the line was not sent and the ticket became done first → resume clears the pending text, Alex never gets it
    it = approved(store)
    m, cards = Muse([OK], photo_replies=list(PHOTO_FAIL)), []
    until_repair(store, it, deps(m, send=lambda card, key: ""))
    done()
    m.replies.append(("succeeded", ok_listing(), "done"))
    assert P.step(store, it["id"], deps(m, send=lambda card, key: "")) == "repair"
    assert P.step(store, it["id"], deps(m, cards)) == "repair" and "待修" in text_of(cards[0][1])   # this round delivers the line first
    assert P.step(store, it["id"], deps(m, cards)) == "done"


def test_listed_item_still_replaces_old_card(store):
    # Red if: after a failed old-card update the item is later listed, the timer stops handling it and the old card keeps asking for manual posting
    it = legacy(store)

    def boom(mid, card):
        raise RuntimeError("Feishu 500")
    m = Muse([("succeeded", ok_listing(), "done")])
    assert P.step(store, it["id"], P.Deps(**{**deps(m).__dict__, "update_card": boom})) == "done"
    updated = []
    P.tick(store, with_update(Muse(), [], updated))
    assert [mid for mid, _ in updated] == ["om_old"]


def test_only_the_database_row_releases_an_item(tmp_path):
    # Red if: a done in the local cache / outbox (not yet in the DB) releases the resume
    bl = B.Backlog(tmp_path)
    one = bl.add("x")
    bl.get = lambda gid: (_ for _ in ()).throw(AssertionError("⛔ read through the cache path"))
    assert R.fix_status(one.id, bl) == "open"
    bl.read_back = lambda gid: None
    assert R.fix_status(one.id, bl) == ""


def test_over_limit_ticket_is_not_merged_with_another_items_auto_ticket(store, tmp_path):
    # Red if: an over-limit ticket is merged into another item's auto ticket, whose done releases this item too
    bl = B.Backlog(tmp_path)
    mk = lambda repairs: R.entered({"repairs": repairs}, "x", brief="x", resume="ready", what="把图发给 Muse 没成")
    a, b = approved(store), approved(store)
    first = R.file_fix(R.order(a, mk(0)), bl)
    second = R.file_fix(R.order(b, mk(R.REPAIR_AUTO_MAX - 1)), bl)
    assert first != second and bl.get(second).auto is False


def test_merge_note_only_in_outbox_is_not_recorded(tmp_path):
    # Red if: the ticket id is bound although the note merged into the old ticket is not in the DB; the old ticket's done releases a fault the DB never recorded
    bl = B.Backlog(tmp_path)
    o = {"title": "代卖发布待修:x", "auto": True, "source": "代卖待修 idle-1", "acceptance": ["修掉"], "notes": "x"}
    gid = R.file_fix(o, bl)
    stale = bl.get(gid)
    bl.read_back = lambda i: stale
    try:
        R.file_fix({**o, "source": "代卖待修 idle-2"}, bl)
    except RuntimeError:
        return
    raise AssertionError("ticket id bound although the note is not in the DB")


def test_old_unknown_card_button_still_records_listed(store):
    # Red if: a result-unknown card delivered before rollout does nothing when tapped; a verified listing cannot be closed
    it = legacy(store, sent_text="x")
    row = store.get(it["id"])
    p = {**row["draft"]["publish"], "stage": "unknown", "sent_cards": [{"key": "idle-pub:x:unknown:k", "message_id": "om_u"}]}
    store.transition(it["id"], "reviewing", expect_rev=row["rev"], draft={**row["draft"], "publish": p})
    D.handle_action(store, {"idle": it["id"], "act": "pub_listed", "pk": p["key"]}, is_owner=True)
    assert store.get(it["id"])["status"] == "listed"


def test_resend_marker_never_pushes_a_fitting_listing_over_limit():
    # Red if: the resume marker pushes a just-fitting final draft over length, so it lands in needs-repair again
    c = {"title": "t", "price_cad": 1, "category": "c", "condition": "u", "description": "d"}
    base = len(P.publish_prompt("idle-1", c, 1))
    full = {**c, "description": "d" * (P.MUSE_MAX - base + 1)}
    assert len(P.publish_prompt("idle-1", full, 1, repairs=1)) == P.MUSE_MAX


@pytest.mark.parametrize("category,shown,decision", [
    ("Baby & Kids", "family", "allow"), ("Baby & Kids", "electronics", "deny"), ("Home Goods", "family", "deny"),
    ("Home Goods", "home", "allow")])
def test_approval_sheet_group_name_is_accepted_only_for_its_category(category, shown, decision):
    # Red if: a real approval sheet (category family) is denied again; or other categories let family through too
    c = {"title": "Chair", "price_cad": 40, "description": "d", "category": category, "condition": "Used - Like New"}
    e = P.approve_expect({"id": "idle-1"}, {"final": c, "photos": 4})
    card = A.Card((0, 0), (0, 0), fields={"title": "Chair", "price": "40 CAD", "description": "d", "category": shown,
                                          "condition": "used like new"}, actions=["create"])
    assert A.judge(card, e)[0] == decision
