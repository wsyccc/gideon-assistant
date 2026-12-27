# -*- coding: utf-8 -*-
"""Model fallback when a publish request returns CANNOT: code gate → tiered subgraph only judges the reason → publish graph resends photos / instruction once → good only after reading the link back.
Muse / photo push / cards / model are all fake, DB is a throwaway PG, checkpoints in memory.

Chinese by design: owner-facing card texts and publish reasons."""
from __future__ import annotations

import pytest

from gideon.adapters import flowgraph as FG
from gideon.agents.base import AgentResult, Attempt
from gideon.dev import backlogdb as BD
from gideon.idle import publish as P
from gideon.idle import publishheal as H
from gideon.idle.store import Store

from .test_idle_publish import CP, FIX, Fixes, LINK, Muse, approved, deps, ok_listing, pub, text_of

NO_PHOTO = "CANNOT: I can't see the photos you sent. Please attach them again."
GLITCH = "CANNOT: The Marketplace tool returned a temporary error, so nothing was published."
OK_REVIEW = ("succeeded", "VERDICT: OK", "done")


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


class Model:
    """Fake single-tier call: answers[tier] = action name; a tier not given = not deployed. Records each tier's task."""

    def __init__(self, **answers):
        self.answers, self.tasks, self.tiers = answers, [], []

    def __call__(self, task, chain=()):
        tier = chain[0]
        self.tiers.append(tier)
        self.tasks.append(task)
        a = self.answers.get(tier)
        if a is None:
            return AgentResult(ok=False, attempts=[Attempt(tier, "unavailable", "not deployed")])
        return AgentResult(ok=True, backend=tier, text=a, data={"action": a, "args": {}, "why": f"理由-{a}"})


def with_agent(m, agent, cards=None, **kw):
    return P.Deps(**{**deps(m, cards, **kw).__dict__, "agent": agent})


def said(m, prefix):
    return [(rid, t) for rid, t in m.said if rid.startswith(prefix)]


def test_missing_photos_resends_album_and_publish_once_then_lists(store):
    # Red if: CANNOT goes straight to manual / instruction resent without resending photos / the old request_id reused / listing not recorded after reading the link back
    it = approved(store)
    m = Muse([OK_REVIEW, ("succeeded", NO_PHOTO, "done"), ("succeeded", ok_listing(), "done")])
    model, cards = Model(qwen=H.PHOTOS), []
    assert P.step(store, it["id"], with_agent(m, model, cards)) == "done"
    assert store.get(it["id"])["status"] == "listed" and pub(store, it["id"])["listing"]["url"] == LINK
    assert [k for k, _ in m.order] == ["chat", "photos", "chat", "photos", "chat"]
    (r1, t1), (r2, t2) = said(m, "idle-pb-")
    assert r1 != r2 and t2.replace(", second attempt", "") == t1 != t2 and m.photos[0][0] != m.photos[1][0] and m.photos[1][1:3] == ("Gideon-" + it["id"], 1)
    assert model.tiers == ["qwen"] and len(cards) == 1 and "已上架" in text_of(cards[0][1])
    assert pub(store, it["id"])["healed"]["action"] == H.PHOTOS


def test_model_sees_cannot_and_scene(store):
    # Red if: the scene misses the CANNOT text / photos sent / photos_seen / the previous publish instruction; the task gets tools or may consult
    it = approved(store)
    m = Muse([OK_REVIEW, ("succeeded", NO_PHOTO, "done")])
    model = Model(qwen="none")
    P.step(store, it["id"], with_agent(m, model))
    task = model.tasks[0]
    for want in ("I can't see the photos you sent", "照片:1 张", "读回:1 张", "RECEIVED: 1", "please publish it on Facebook"):
        assert want in task.prompt, want
    assert task.tools == "none" and task.consults == 0 and task.expect == "json" and task.web is False


def test_temporary_glitch_resends_photos_and_the_same_instruction(store):
    # Red if: a one-off glitch without resending photos first (old ones may no longer be the latest) / instruction content changed / word for word as before (peek would match the old bubble)
    it = approved(store)
    m = Muse([OK_REVIEW, ("succeeded", GLITCH, "done"), ("succeeded", ok_listing(), "done")])
    assert P.step(store, it["id"], with_agent(m, Model(qwen=H.GLITCH))) == "done"
    assert [k for k, _ in m.order] == ["chat", "photos", "chat", "photos", "chat"]
    (r1, t1), (r2, t2) = said(m, "idle-pb-")
    assert r1 != r2 and t1 != t2 and t2.replace(", second attempt", "") == t1


@pytest.mark.parametrize("answer,again,plain", [
    (H.PHOTOS, NO_PHOTO, "Muse 说收不到照片,尝试补发一次,仍不行"),
    (H.GLITCH, GLITCH, "Muse 说这次没发成,尝试重发一次发布指令,仍不行"),
])
def test_second_cannot_waits_for_repair_and_never_heals_twice(store, answer, again, plain):
    # Red if: resends again after already retrying once (loop / duplicate send) / card reason not in plain words
    it = approved(store)
    m = Muse([OK_REVIEW, ("succeeded", NO_PHOTO if answer == H.PHOTOS else GLITCH, "done"), ("succeeded", again, "done")])
    model, cards = Model(qwen=answer), []
    assert P.step(store, it["id"], with_agent(m, model, cards)) == "repair"
    for _ in range(2):
        assert P.step(store, it["id"], with_agent(m, model, cards)) == "repair"
    assert len(said(m, "idle-pb-")) == 2 and model.tiers == ["qwen"] and len(cards) == 1
    assert plain in pub(store, it["id"])["reason"] and "我记了修复单" in text_of(cards[0][1])


def test_unknown_after_resend_is_not_resent_again(store):
    # Red if: sends again after an unknown outcome following a resend / treated as safe to post by hand (may already be listed; Alex must check first)
    it = approved(store)
    m = Muse([OK_REVIEW, ("succeeded", GLITCH, "done"), ("unknown", "", "")])
    cards = []
    d = with_agent(m, Model(qwen=H.GLITCH), cards)
    assert P.step(store, it["id"], d) == "unknown"
    assert P.step(store, it["id"], d) == "unknown" and len(said(m, "idle-pb-")) == 2
    assert "结果不明" in text_of(cards[-1][1]) and "尝试重发一次发布指令,之后结果不明" in text_of(cards[-1][1])


def test_photo_resend_without_confirmation_waits_for_repair(store):
    # Red if: publish still requested after Muse didn't confirm the resent photos / reason doesn't say a resend happened
    it = approved(store)
    m = Muse([OK_REVIEW, ("succeeded", NO_PHOTO, "done")], photo_replies=[
        ("succeeded", {"reply": "RECEIVED: 1", "reply_status": "done", "photos_seen": 1}, "ok"),
        ("succeeded", {"reply": "I see nothing", "reply_status": "done", "photos_seen": 1}, "ok")])
    cards = []
    assert P.step(store, it["id"], with_agent(m, Model(qwen=H.PHOTOS), cards)) == "repair"
    assert len(said(m, "idle-pb-")) == 1 and "尝试补发一次,仍不行" in pub(store, it["id"])["reason"]


def test_all_tiers_say_none_waits_for_repair_with_plain_reason(store):
    # Red if: resends although the model says it can't be fixed / card lacks Muse's words and the plain judgement
    it = approved(store)
    m = Muse([OK_REVIEW, ("succeeded", "CANNOT: I can't publish this, the account is restricted.", "done")])
    model, cards = Model(qwen="none", codex="none"), []
    assert P.step(store, it["id"], with_agent(m, model, cards)) == "repair"
    why = pub(store, it["id"])["reason"]
    assert "account is restricted" in why and "理由-none" in why and len(said(m, "idle-pb-")) == 1
    assert model.tiers[:2] == ["qwen", "codex"]


def test_next_tier_fixes_after_first_unavailable(store):
    # Red if: local tier not deployed goes straight to Alex without escalating
    it = approved(store)
    m = Muse([OK_REVIEW, ("succeeded", NO_PHOTO, "done"), ("succeeded", ok_listing(), "done")])
    model = Model(codex=H.PHOTOS)
    assert P.step(store, it["id"], with_agent(m, model)) == "done"
    assert model.tiers == ["qwen", "codex"] and pub(store, it["id"])["healed"]["by"] == "codex"


@pytest.mark.parametrize("action", ["change_price", "edit_copy", "tap_allow", "publish_again"])
def test_model_cannot_pick_actions_outside_whitelist(store, action):
    # Red if: model says change price / edit copy / tap allow and it gets executed
    it = approved(store)
    m = Muse([OK_REVIEW, ("succeeded", NO_PHOTO, "done")])
    assert P.step(store, it["id"], with_agent(m, Model(qwen=action))) == "repair"
    assert len(said(m, "idle-pb-")) == 1 and len(m.photos) == 1 and "healed" not in pub(store, it["id"])


def test_agent_crash_and_no_agent_fall_back_to_repair(store):
    # Red if: an error judging the reason stalls the publish graph at heal / blind fix on a machine with no model
    def boom(task, chain=()):
        raise RuntimeError("gateway down")
    for agent in (boom, None):
        it = approved(store)
        m = Muse([OK_REVIEW, ("succeeded", NO_PHOTO, "done")])
        assert P.step(store, it["id"], with_agent(m, agent)) == "repair"
        assert len(said(m, "idle-pb-")) == 1


def test_cannot_read_by_peek_heals_too(store):
    # Red if: CANNOT seen by peek while waiting for the link skips the fallback / previous approval or readback state carried into the resend
    it = approved(store)
    m = Muse([OK_REVIEW, ("succeeded", "Working on it.", "done"), ("succeeded", ok_listing(), "done")],
             peeks=[{"found": True, "status": "done", "reply": NO_PHOTO}])
    d = with_agent(m, Model(qwen=H.PHOTOS))
    assert P.step(store, it["id"], d) == "await_link"
    assert P.step(store, it["id"], d) == "done"
    assert len(said(m, "idle-pb-")) == 2 and len(m.photos) == 2


@pytest.mark.parametrize("reply", [
    "CANNOT: I'm not sure whether the listing was published, please check.",
    "CANNOT: the request timed out while publishing the photos.",
    "CANNOT: I was able to publish it but the photos did not attach.",
    "CANNOT: I couldn't verify if it went through; the photos are missing.",
    "CANNOT: the photos are missing from the listing that is now live.",
    "CANNOT: photos missing. STATUS: DRAFT",
    f"CANNOT: the photos did not load, see {LINK.replace('/item/', '/you/')} - it is already listed",
    "CANNOT: it was submitted for review without the photos.",
    "CANNOT: I couldn't attach the photos to the ad I added to Marketplace.",
    "CANNOT: the photos didn't load into the existing listing.",
    "CANNOT: The photos are missing, but buyers can see the ad.",
    "CANNOT: the pictures are missing although it is visible online.",
])
def test_maybe_published_never_retries_and_tells_alex_to_check(store, reply):
    # Red if: may already be out yet auto resends (duplicate listing)
    it = approved(store)
    m = Muse([OK_REVIEW, ("succeeded", reply, "done")])
    model, cards = Model(qwen=H.PHOTOS), []
    stage = P.step(store, it["id"], with_agent(m, model, cards))
    assert stage == "unknown" and not model.tiers and len(said(m, "idle-pb-")) == 1 and not FIX[0].orders
    assert "Your listings" in text_of(cards[-1][1])


@pytest.mark.parametrize("reply,why", [
    ("CANNOT: I can't reach the photo in the phone gallery album Gideon-idle-941539d0. Please attach the photo in chat.",
     "I can't reach the photo in the phone gallery album Gideon-idle-941539d0. Please attach the photo in chat."),
    ("CANNOT: I didn't receive any photos, so I can't publish the listing.", "I didn't receive any photos"),
    ("CANNOT: The pictures are missing. Please send them again so I can publish.", "The pictures are missing."),
    ("CANNOT: I wasn’t able to publish it, the tool errored.", "I wasn’t able to publish it"),
    ("CANNOT: nothing was published.", "nothing was published."),
])
def test_code_gate_lets_clear_failures_through(reply, why):
    # Red if: clear not-published replies (the lamp-holder case) are blocked by the code gate and never fixed
    assert H.blocked({}, reply, why, maybe_sent=False) is None


def test_code_gate_blocks_unrelated_reasons_and_approval_history():
    # Red if: reasons unrelated to photos and not clearly unsent go to the model / resend after an approval dialog appeared
    assert H.blocked({}, "CANNOT: Facebook is not connected", "Facebook is not connected", maybe_sent=False) == ""
    for flag in ({"approve": {"state": "allowed"}}, {"allow_told": True}, {"dup_told": True}):
        assert "审批单" in H.blocked(flag, NO_PHOTO, NO_PHOTO, maybe_sent=False)
    assert "Your listings" in H.blocked({}, NO_PHOTO, NO_PHOTO, maybe_sent=True)


def test_heal_interrupted_rejudges_without_sending_twice(store):
    # Red if: process killed while judging, resume treats it as unknown / fixes twice
    it = approved(store)
    m = Muse([OK_REVIEW, ("succeeded", NO_PHOTO, "done"), ("succeeded", ok_listing(), "done")])

    def killed(task, chain=()):
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        P.step(store, it["id"], with_agent(m, killed))
    assert pub(store, it["id"])["stage"] == "heal"
    assert P.step(store, it["id"], with_agent(m, Model(qwen=H.PHOTOS))) == "done"
    assert len(said(m, "idle-pb-")) == 2


def test_heal_blocks_other_items_from_sending_photos(store):
    # Red if: while one item is being judged another slips in and sends photos, so "the photos just sent" points wrong
    a, b = approved(store), approved(store)
    P.start(store, a)
    row = store.get(a["id"])
    store.transition(a["id"], "publishing", expect=row["status"], expect_rev=row["rev"],
                     draft={**row["draft"], "publish": {**row["draft"]["publish"], "stage": "heal"}})
    assert P._other_publishing(store, b["id"]) == a["id"]


def test_listing_rejected_after_successful_heal_is_not_blamed_on_it(store):
    # Red if: heal succeeded into review, rejected by FB days later, and the card still says "retried once, still failed"
    it = approved(store)
    m = Muse([OK_REVIEW, ("succeeded", NO_PHOTO, "done"),
              ("succeeded", "STATUS: IN_REVIEW LINK: none", "done")])
    d = with_agent(m, Model(qwen=H.PHOTOS))
    assert P.step(store, it["id"], d) == "in_review"
    assert P._healed(pub(store, it["id"]), ",仍不行:", "Facebook 审核没通过") == "Facebook 审核没通过"


def test_heal_keeps_copy_out_of_checkpoints(store, checkpoints):
    # Red if: the tiered subgraph attaches to the publish graph's checkpointer, writing Muse's words / ad copy into checkpoints
    it = approved(store)
    m = Muse([OK_REVIEW, ("succeeded", NO_PHOTO, "done"), ("succeeded", ok_listing(), "done")])
    P.step(store, it["id"], with_agent(m, Model(qwen=H.PHOTOS)))
    blob = repr(list(checkpoints.list(None))) + repr(checkpoints.blobs) + repr(checkpoints.writes)
    assert "I can't see the photos" not in blob and "Works well" not in blob


def test_real_deps_wire_the_runner(monkeypatch):
    # Red if: real deps forget to wire the model (always manual) / bypass the unified entry
    from gideon.agents import runner as AR
    from gideon.idle import cli as C
    seen = []
    monkeypatch.setattr(AR, "run_agent", lambda task, backends=None, chain=(): seen.append((task, chain)) or "r")
    d = C.publish_deps(True)
    assert d.agent("t", ("qwen",)) == "r" and seen == [("t", ("qwen",))]


@pytest.mark.parametrize("via", ["chat", "peek"])
def test_truncated_reply_is_not_healed(store, via):
    # Red if: reply not read in full (rest may hold a link / review status) yet resent on the first half's CANNOT
    it = approved(store)
    cut = ("succeeded", NO_PHOTO, "done")
    m = Muse([OK_REVIEW, cut] if via == "chat" else [OK_REVIEW, ("succeeded", "Working on it.", "done")],
             peeks=[{"found": True, "status": "done", "reply": NO_PHOTO, "truncated": True}])
    if via == "chat":
        real = m.chat
        m.chat = lambda text, rid: (lambda st, res, msg: (st, {**res, "truncated": rid.startswith("idle-pb-")}, msg))(*real(text, rid))
    model, cards = Model(qwen=H.PHOTOS), []
    d = with_agent(m, model, cards)
    stage = P.step(store, it["id"], d)
    if via == "peek":
        stage = P.step(store, it["id"], d)
    assert stage == "unknown" and not model.tiers and len(said(m, "idle-pb-")) == 1
    assert "没读全" in text_of(cards[-1][1])


def test_second_cannot_with_review_state_keeps_check_listings_warning(store):
    # Red if: CANNOT again after one retry and even the "check Your listings first" reminder is dropped
    it = approved(store)
    m = Muse([OK_REVIEW, ("succeeded", NO_PHOTO, "done"),
              ("succeeded", "CANNOT: photos missing. STATUS: IN_REVIEW", "done")])
    cards = []
    assert P.step(store, it["id"], with_agent(m, Model(qwen=H.PHOTOS), cards)) == "unknown"
    assert "Your listings" in text_of(cards[-1][1])


def test_glitch_read_by_peek_resends_photos_first(store):
    # Red if: a glitch seen by a later-round peek resends the instruction without resending photos (other images may have entered the chat)
    it = approved(store)
    m = Muse([OK_REVIEW, ("succeeded", "Working on it.", "done"), ("succeeded", ok_listing(), "done")],
             peeks=[{"found": True, "status": "done", "reply": GLITCH}])
    d = with_agent(m, Model(qwen=H.GLITCH))
    assert P.step(store, it["id"], d) == "await_link"
    assert P.step(store, it["id"], d) == "done"
    assert [k for k, _ in m.order] == ["chat", "photos", "chat", "photos", "chat"]


def test_scene_sent_to_models_is_redacted():
    # Red if: house number, phone, email in chat text / final copy go to cloud models as is
    said_by_muse = "CANNOT: photos missing. Pickup at 9021 Alder Road, call 604-555-1234 or a@b.com"
    scene = H.scene_of({"sent_text": said_by_muse, "photos_reply": said_by_muse}, said_by_muse, said_by_muse)
    blob = repr(scene)
    assert "Alder Road" not in blob and "555-1234" not in blob and "a@b.com" not in blob


@pytest.mark.parametrize("learn,records", [(True, 1), (False, 0)])
def test_unverified_judgement_stays_out_of_mistake_book(store, monkeypatch, learn, records):
    # Red if: judged reason from the cloud written into the mistake book as truth before the fix is read back
    from gideon.agents import ladder as L
    from gideon.agents import mistakebook as MB
    got = []
    monkeypatch.setattr(MB, "safe_record", lambda **kw: got.append(kw))
    real = L.ladder
    if learn:                            # control: same flow with learn on records one (proves this test can reach it)
        monkeypatch.setattr(L, "ladder", lambda *a, **kw: real(*a, **{**kw, "learn": True}))
    assert H.diagnose(H.scene_of({}, NO_PHOTO, NO_PHOTO), Model(qwen="none", codex=H.PHOTOS))[:2] == (H.PHOTOS, "codex")
    assert len(got) == records


def test_retry_instruction_keeps_owner_privacy_exception(store):
    # Red if: resend text carries "second attempt" and the privacy exception compares the old text → owner-approved ads with an address blocked on resend
    it = approved(store)
    m = Muse([OK_REVIEW, ("succeeded", NO_PHOTO, "done"), ("succeeded", ok_listing(), "done")])
    P.step(store, it["id"], with_agent(m, Model(qwen=H.PHOTOS)))
    second = said(m, "idle-pb-")[1][1]
    p = pub(store, it["id"])
    assert second == P.publish_prompt(it["id"], p["final"], p["photos"], retry=True) and "second attempt" in second
