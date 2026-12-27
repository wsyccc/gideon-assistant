# -*- coding: utf-8 -*-
"""Consignment publishing as a LangGraph graph (doc docs/design/idle-publish-graph.md): one case per conditional edge,
full-graph paths cover every conditional edge (missing_edges == []), replay shows sent is never re-sent (sent not re-entered), waiting for Alex stops at interrupt,
threads wrap up; also covers three follow-on bugs. The DB is a throwaway PG, checkpoints are in memory (production: NAS PG),
Muse / photo push / cards are all fake."""
from __future__ import annotations

import contextlib
from datetime import timedelta
from pathlib import Path

import pytest

from gideon.adapters import flowgraph as FG
from gideon.agents.base import AgentResult
from gideon.core.executor import BeforeEffectError
from gideon.dev import backlogdb as BD
from gideon.idle import draft as D
from gideon.idle import publish as P
from gideon.idle.store import Store

from .test_idle_publish import CP, FIX, Fixes, LINK, NOW, Muse, approved, deps, in_review, ok_listing, pub


@pytest.fixture(autouse=True)
def checkpoints():
    """In-memory checkpoints shared by this test (same CP as test_idle_publish's deps(); production is NAS PG)."""
    CP[:] = [FG.memory_checkpointer()]
    FIX[:] = [Fixes()]
    yield CP[0]


@pytest.fixture
def store(pgdb):
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    return Store(c.pg("gideon_rw", name))

ROOT = Path(__file__).resolve().parents[1]


def app_for(store, m, key, **kw):
    return P.Round(store, deps(m, **kw), key.rsplit("-", 1)[0], key, "rnd-test").build(CP[0])


def walk(store, m, it_or_key, laps=0, **kw):
    """Run a new thread once from the DB's current state (the DB is the source of truth: a new thread from any state follows it) → (end state, path)."""
    key = it_or_key if isinstance(it_or_key, str) else P._key_of(store.get(it_or_key["id"]))
    final, path = FG.trace(app_for(store, m, key, **kw), {"iid": key.rsplit("-", 1)[0], "key": key, "laps": laps},
                           FG.thread_config(P.FLOW, key))
    return final, path


def set_pub(store, iid, to=None, **over):
    row = store.get(iid)
    p = {**(row["draft"].get("publish") or {}), **over}
    return store.transition(iid, to or row["status"], expect=row["status"], expect_rev=row["rev"],
                            draft={**row["draft"], "publish": p})


def started(store):
    """approved → start lands on reviewing/photos (phone untouched)."""
    it = approved(store)
    return P.start(store, it)


# ---------- each conditional edge (feed facts only, do not run the graph) ----------
BASE = {"present": True, "key_ok": True, "laps": 1, "status": "reviewing", "stage": "photos"}


@pytest.mark.parametrize("facts,dst", [
    ({"present": False}, FG.END),                                  # gone: the item left the publish flow
    ({"key_ok": False}, FG.END),                                   # gone: superseded by a new approval
    ({"laps": P.LAPS + 1}, "park"),                                # spent
    ({"status": "approved"}, "start"),
    ({"notice": True}, "park"),                                    # hold: card not sent ⛔ do not advance
    ({"status": "listed", "stage": "done"}, FG.END),               # finished
    ({"stage": "await_alex"}, "alex"), ({"stage": "manual"}, "alex"), ({"stage": "unknown"}, "alex"),
    ({"problem": "没有价格"}, "rescue"),
    ({"busy": "打卡时段"}, "park"),
    ({"stage": "ready", "queued": "idle-other"}, "park"),
    ({"stage": "weird"}, "alex"),                                 # odd: unknown sub-step, wait for the DB to change
    ({}, "photos"), ({"stage": "review"}, "review"), ({"stage": "ready"}, "ready"),
    ({"stage": "photos_sent"}, "stale"), ({"stage": "sent"}, "crashed"),
    ({"stage": "await_link", "status": "publishing"}, "await_link"), ({"stage": "in_review", "status": "publishing"}, "in_review"),
    ({"stage": "heal", "status": "publishing"}, "heal"),
])
def test_flush_routes_each_label(facts, dst):
    # Red if: changing any pick condition (order / label / target) turns the matching case red
    assert FG.route(P.graph(), "flush", {**BASE, **facts}) == dst


@pytest.mark.parametrize("src,facts,dst", [
    ("photos", {"acted": True, "stage": "review"}, "flush"), ("photos", {"acted": True, "stage": "photos"}, "park"),
    ("photos", {"acted": False, "stage": "photos"}, "flush"),      # DB is no longer at this step (resume after crash / superseded): back to flush to re-judge from the DB
    ("review", {"acted": True, "stage": "ready"}, "flush"), ("review", {"acted": True, "stage": "review"}, "park"),
    ("review", {"acted": True, "stage": "review", "status": "chatting"}, "flush"),    # the sale is back to chat: back to flush to end the thread
    ("ready", {"acted": True, "stage": "photos_sent"}, "publish"), ("ready", {"acted": True, "stage": "manual"}, "tell"),
    ("ready", {"acted": False, "stage": "ready"}, "flush"),
    ("publish", {"acted": True}, "tell"), ("publish", {"acted": False}, "flush"),
    ("heal", {"acted": True, "stage": "ready"}, "flush"),
    ("heal", {"acted": True, "stage": "manual"}, "tell"), ("heal", {"acted": False, "stage": "heal"}, "flush"),
    ("tell", {"status": "publishing", "stage": "heal", "notice": False}, "flush"),
    ("tell", {"status": "listed", "notice": False}, FG.END), ("tell", {"status": "listed", "notice": True}, "park"),
    ("tell", {"status": "publishing"}, "park"),
    ("tell", {"present": False, "status": "withdrawn"}, FG.END), ("tell", {"key_ok": False, "status": "publishing"}, FG.END),
])
def test_after_stage_routes(src, facts, dst):
    # Red if: photo push / review without sub-step change still returns to flush (retries burned in one round), failed photo send counts as published-call, a publish node that did nothing counts as sent, thread ends before the listed card is sent
    assert FG.route(P.graph(), src, {"status": "reviewing", "present": True, "key_ok": True, **facts}) == dst


def test_graph_doc_matches_and_inventory_marked():
    # Red if: the graph changed but the doc's diagram did not; the inventory table is not marked migrated
    assert FG.doc_problem(P.graph(), ROOT / "docs/design/idle-publish-graph.md", "idle-publish") is None
    row = next(r for r in (ROOT / "docs/design/langgraph-inventory.md").read_text().splitlines() if "idle/publish.py::step" in r)
    assert "已迁移" in row or "migrated" in row.lower()


# ---------- full-graph runs: real paths (one function per scene; one case each + a last case running all in order to check missing_edges) ----------
def s_happy(store):
    # Red if: one approved round does not reach listing; the thread does not end after the listed card (piles up as interrupted)
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done"), ("succeeded", ok_listing(), "done")])
    _, path = walk(store, m, it)
    assert path == ["flush", "start", "flush", "photos", "flush", "review", "flush", "ready", "publish", "tell"]
    assert store.get(it["id"])["status"] == "listed" and len(m.said) == 2
    return [path]


def s_parks(store):
    # Red if: failure / phone busy / card not sent / unknown sub-step / too many pushes in a round do not stop at park (keeps pushing, burns the retries)
    out = []
    a = started(store)
    _, path = walk(store, Muse(), a, photos=lambda it: (_ for _ in ()).throw(BeforeEffectError("adb disconnected")))
    assert path == ["flush", "photos", "park", "__interrupt__"]                  # photo push failure counted: stuck
    out.append(path)
    b = set_pub(store, started(store)["id"], stage="review")
    _, path = walk(store, Muse([("failed", "", "", "输入框读回对不上")]), b)
    assert path == ["flush", "review", "park", "__interrupt__"]                  # review not sent: stuck
    out.append(path)
    final = P.copy_of(store.get(b["id"])["draft"])
    c = set_pub(store, started(store)["id"], stage="ready", final=final, album="Gideon-x", photos=1)
    _, path = walk(store, Muse(photo_replies=[("failed", {}, "选择器认不出")]), c)
    assert path == ["flush", "ready", "tell", "park", "__interrupt__"]           # photo send failed: not_sent → tell → wait
    out.append(path)
    d = started(store)
    _, path = walk(store, Muse(), d, laps=P.LAPS)
    assert path == ["flush", "park", "__interrupt__"]                            # spent
    out.append(path)
    e = set_pub(store, started(store)["id"], notice={"key": "k", "card": {}})
    _, path = walk(store, Muse(), e, send=lambda card, key: "")
    assert path == ["flush", "park", "__interrupt__"]                            # hold: card not sent
    out.append(path)
    f = set_pub(store, started(store)["id"], stage="weird")
    _, path = walk(store, Muse(), f)
    assert path == ["flush", "alex", "__interrupt__"]                           # odd: wait for the DB to change
    out.append(path)
    g = started(store)
    key = P._key_of(store.get(g["id"]))
    busy = P.Deps(**{**deps(Muse()).__dict__, "busy": lambda now: "打卡时段"})
    _, path = FG.trace(P.Round(store, busy, g["id"], key, "r").build(CP[0]), {"iid": g["id"], "key": key, "laps": 0},
                       FG.thread_config(P.FLOW, key))
    assert path == ["flush", "park", "__interrupt__"]                            # busy
    out.append(path)
    h = set_pub(store, started(store)["id"], stage="ready")

    def swapped(now):                    # Alex taps "I'll post it myself" while flush probes the phone: the ready node re-reads the DB on entry and it is no longer ready
        set_pub(store, h["id"], stage="manual", reason="Alex 选择自己发")
        return ""
    key = P._key_of(store.get(h["id"]))
    raced = P.Deps(**{**deps(Muse()).__dict__, "busy": swapped})
    _, path = FG.trace(P.Round(store, raced, h["id"], key, "r").build(CP[0]), {"iid": h["id"], "key": key, "laps": 0},
                       FG.thread_config(P.FLOW, key))
    assert path == ["flush", "ready", "flush", "alex", "__interrupt__"]         # ready:skipped
    return [*out, path]


def s_queued_rescue_stale_crashed(store):
    # Red if: photos are sent while another item awaits the publish reply; a draft that cannot be given to Muse is not moved to manual; items in photos_sent / sent are not handled as "old photos resend / result unknown"
    out = []
    a = set_pub(store, started(store)["id"], to="publishing", stage="sent", rid="x", sent_at=NOW.isoformat())
    b = set_pub(store, started(store)["id"], stage="ready")
    out.append(walk(store, Muse(), b)[1])
    assert out[-1] == ["flush", "park", "__interrupt__"]                         # queued
    m = Muse()
    out.append(walk(store, m, a)[1])
    assert out[-1] == ["flush", "crashed", "flush", "alex", "__interrupt__"] and not m.said
    assert pub(store, a["id"])["stage"] == "unknown"
    c = started(store)
    c = set_pub(store, c["id"], orig={**pub(store, c["id"])["orig"], "price_cad": None})
    out.append(walk(store, Muse(), c)[1])
    assert out[-1] == ["flush", "rescue", "flush", "alex", "__interrupt__"]
    e = started(store)
    e = set_pub(store, e["id"], stage="photos_sent", final=pub(store, e["id"])["orig"], album="Gideon-x", photos=1)
    m = Muse([("succeeded", ok_listing(), "done")])
    out.append(walk(store, m, e)[1])
    assert out[-1] == ["flush", "stale", "flush", "ready", "publish", "tell"] and len(m.photos) == 1
    return out


def s_waits(store):
    # Red if: waiting for link / under review does not stop at park; listed items without a card keep running; a superseded thread does not end
    out = []
    a = started(store)
    a = set_pub(store, a["id"], to="publishing", stage="await_link", final=pub(store, a["id"])["orig"], rid="r",
                sent_text="t", sent_at=NOW.isoformat(), polls=0)
    m = Muse(peeks=[{"found": False}])
    out.append(walk(store, m, a)[1])
    assert out[-1] == ["flush", "await_link", "tell", "park", "__interrupt__"] and m.peeked
    b = started(store)
    b = set_pub(store, b["id"], to="publishing", stage="in_review", final=pub(store, b["id"])["orig"], rid="r",
                review_at=NOW.isoformat())
    out.append(walk(store, Muse(), b)[1])
    assert out[-1] == ["flush", "in_review", "tell", "park", "__interrupt__"]
    e = started(store)
    e = set_pub(store, e["id"], to="publishing", stage="in_review", final=pub(store, e["id"])["orig"], rid="r",
                review_at=NOW.isoformat())

    def withdrawn_meanwhile():           # Alex withdraws this item during this round: tell reads it is out of the publish flow → thread ends
        row = store.get(e["id"])
        if row["status"] != "withdrawn":
            store.transition(e["id"], "withdrawn", expect=row["status"], expect_rev=row["rev"])
        return NOW
    out.append(walk(store, Muse(), e, now=withdrawn_meanwhile)[1])
    assert out[-1] == ["flush", "in_review", "tell"]                             # tell:gone → END
    c = set_pub(store, started(store)["id"], to="listed", stage="done", listing={"manual": True})
    out.append(walk(store, Muse(), c)[1])
    assert out[-1] == ["flush"]                                                  # finished → END
    d = started(store)
    out.append(walk(store, Muse(), d["id"] + "-999")[1])
    assert out[-1] == ["flush"]                                                  # gone (superseded) → END
    return out


def s_reentry(store):
    # Replay of "never re-send": killed after asking to publish (DB says sent, checkpoint at the publish node); a new process resumes into publish → not this round and
    # the DB is not photos_sent → no action → back to flush → crashed → unknown, ⛔ no second ask; later rounds only wait for Alex.
    # Red if: the publish node ignores the round number / does not check that the DB is photos_sent (re-entry after crash asks to publish again)
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done")])

    def crash(text, rid):
        if rid.startswith("idle-pb-"):
            assert pub(store, it["id"])["stage"] == "sent"
            raise KeyboardInterrupt
        return Muse.chat(m, text, rid)
    m.chat = crash
    with pytest.raises(KeyboardInterrupt):
        P.step(store, it["id"], deps(m))
    key = P._key_of(store.get(it["id"]))
    m2 = Muse()
    app = app_for(store, m2, key)
    cfg = FG.thread_config(P.FLOW, key)
    assert app.get_state(cfg).next == ("publish",)                              # checkpoint stopped at the publish-asking node
    path = [n for chunk in app.stream(None, cfg, stream_mode="updates") for n in chunk]
    assert path[:4] == ["publish", "flush", "crashed", "flush"] and not m2.said   # no re-send on re-entry, unknown result goes to Alex
    assert pub(store, it["id"])["stage"] == "unknown"
    for _ in range(3):
        assert P.step(store, it["id"], deps(m2)) == "unknown"
    assert not m2.said and not m2.photos
    return [path]


def s_heal(store):
    # Red if: CANNOT is judged only next round / remedy does not resend photos first / no card when it cannot be judged / acts although the DB is no longer heal
    out = []
    glitch = "CANNOT: temporary tool error, nothing was published."
    photos = "CANNOT: I can't see the photos."

    def run(reply, action):
        it = approved(store)
        m = Muse([("succeeded", "VERDICT: OK", "done"), ("succeeded", reply, "done"), ("succeeded", ok_listing(), "done")])
        key = f"{it['id']}-{it['rev']}"

        def agent(task, chain=()):
            return AgentResult(ok=True, data={"action": action, "args": {}})
        d = P.Deps(**{**deps(m).__dict__, "agent": agent})
        _, path = FG.trace(P.Round(store, d, it["id"], key, "rnd").build(CP[0]), {"iid": it["id"], "key": key, "laps": 0},
                           FG.thread_config(P.FLOW, key))
        out.append(path)
        return path, m
    path, m = run(glitch, "temporary_glitch")
    assert path[-7:] == ["tell", "flush", "heal", "flush", "ready", "publish", "tell"] and len(m.photos) == 2
    path, m = run(photos, "photos_missing")
    assert path[-7:] == ["tell", "flush", "heal", "flush", "ready", "publish", "tell"] and len(m.photos) == 2
    path, m = run(photos, "none")
    assert path[-5:] == ["flush", "heal", "tell", "park", "__interrupt__"]

    it = set_pub(store, started(store)["id"], to="publishing", stage="heal", cannot="x", last_reply=photos, rid="r")
    key = P._key_of(store.get(it["id"]))
    r = P.Round(store, deps(Muse()), it["id"], key, "rnd")
    real_at = r._at

    def moved(stage):                    # Alex changes the DB after flush judged and before heal is entered: the node re-reads and finds it is no longer heal
        if stage == "heal":
            set_pub(store, it["id"], stage="manual", reason="x")
        return real_at(stage)
    r._at = moved
    _, path = FG.trace(r.build(CP[0]), {"iid": it["id"], "key": key, "laps": 0}, FG.thread_config(P.FLOW, key))
    assert path[:3] == ["flush", "heal", "flush"]                                # heal:skipped
    return [*out, path]


@pytest.mark.parametrize("scene", [s_happy, s_parks, s_queued_rescue_stale_crashed, s_waits, s_reentry, s_heal])
def test_walk(store, scene):
    scene(store)


def test_every_conditional_edge_walked(store):
    # Red if: an edge / label added to the graph is walked by no real path
    paths = [p for scene in (s_happy, s_parks, s_queued_rescue_stale_crashed, s_reentry, s_heal, s_waits) for p in scene(store)]   # the item s_waits leaves waiting for a link would block later photo sends, so it goes last
    assert FG.missing_edges(P.graph(), paths) == []


# ---------- waiting for Alex: interrupt + existing cards ----------
def test_await_alex_parks_in_interrupt_and_button_resumes(store, checkpoints):
    # Red if: the thread does not stop at alex's interrupt while awaiting Alex (asks Muse every round); after "use the original" is tapped the next round does not continue
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: CHANGES PRICE: 160 REASON: comps lower", "done")])
    cards = []
    assert P.step(store, it["id"], deps(m, cards)) == "await_alex"
    key = pub(store, it["id"])["key"]
    app = app_for(store, m, key)
    snap = app.get_state(FG.thread_config(P.FLOW, key))
    assert snap.next == ("alex",) and snap.interrupts[0].value["wait"] == "alex"
    assert checkpoints.status(f"{P.FLOW}:{key}") == "interrupted"
    for _ in range(2):
        assert P.step(store, it["id"], deps(m, cards)) == "await_alex" and len(m.said) == 1 and len(cards) == 1
    resp, _ = D.handle_action(store, {"idle": it["id"], "act": "pub_keep", "pk": key}, is_owner=True)
    assert resp["toast"]["type"] == "success"
    m.replies.append(("succeeded", ok_listing(), "done"))
    assert P.step(store, it["id"], deps(m, cards)) == "done" and "PRICE: 170 CAD" in m.said[-1][1]
    assert checkpoints.status(f"{P.FLOW}:{key}") == "done"                      # listed card sent → thread ends (can be pruned)
    assert P.step(store, it["id"], deps(m, cards)) == "done" and len(m.said) == 2   # Muse is not asked again


def test_manual_listed_closes_thread_once(store, checkpoints):
    # Red if: after Alex taps "already on Marketplace" the thread stays at alex forever (interrupted piles up); or every later round queries checkpoints for it
    it = approved(store)
    cards = []
    assert P.step(store, it["id"], deps(Muse([("succeeded", "VERDICT: OK", "done"), ("unknown", "", "")]), cards)) == "unknown"
    key = pub(store, it["id"])["key"]
    assert checkpoints.status(f"{P.FLOW}:{key}") == "interrupted"
    D.handle_action(store, {"idle": it["id"], "act": "pub_found", "pk": key}, is_owner=True)
    assert P.tick(store, deps(Muse(), cards)) == {it["id"]: "done"}
    assert checkpoints.status(f"{P.FLOW}:{key}") == "done" and pub(store, it["id"])["closed"] is True
    assert P.tick(store, deps(Muse(), cards)) == {}


def test_reapproval_closes_superseded_thread(store, checkpoints):
    # Red if: re-approval after a revised draft starts a new thread while the old publish thread stays at alex and never ends
    it = approved(store, price_cad=None)
    assert P.step(store, it["id"], deps(Muse())) == "repair"
    old = pub(store, it["id"])["key"]
    row = store.get(it["id"])
    store.transition(it["id"], "revising", expect="reviewing", expect_rev=row["rev"])
    row = store.get(it["id"])
    store.transition(it["id"], "drafted", expect="revising", draft={**row["draft"], "price_cad": 170})
    store.transition(it["id"], "approved", expect="drafted")
    m = Muse([("succeeded", "VERDICT: OK", "done"), ("succeeded", ok_listing(), "done")])
    assert P.step(store, it["id"], deps(m)) == "done"
    assert checkpoints.status(f"{P.FLOW}:{old}") == "done" and pub(store, it["id"])["key"] != old


def test_lost_checkpoint_still_never_resends(store):
    # Red if: checkpoints lost (DB changed / wiped), it starts over and asks to publish again — the DB is the source of truth
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done"), ("succeeded", "Waiting for your approval.", "approval")])
    assert P.step(store, it["id"], deps(m)) == "await_link"
    CP[0] = FG.memory_checkpointer()
    m2 = Muse(peeks=[{"found": True, "status": "done", "reply": ok_listing()}])
    assert P.step(store, it["id"], deps(m2)) == "done" and not m2.said and not m2.photos


def test_checkpoint_store_down_skips_round_without_crash(store):
    # Red if: an unreachable checkpoint DB makes the whole round raise (buyers / keepalive do not run either), or it advances without checkpoints
    it = approved(store)
    m = Muse()

    @contextlib.contextmanager
    def down(flow):
        raise FG.FlowError("unreachable")
        yield
    out = P.tick(store, P.Deps(**{**deps(m).__dict__, "checkpoints": down}))
    assert out == {"checkpoint": "error:FlowError"} and store.get(it["id"])["status"] == "approved" and not m.said


# ---------- fixed along the way ----------
def test_rejected_receipt_with_link_is_not_listed(store):
    # Red if: a publish reply "STATUS: REJECTED" carrying the original listing link → first recorded as listed by the link
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done"),
              ("succeeded", f"STATUS: REJECTED LINK: {LINK} TITLE: Sony WH-1000XM4 headphones PRICE: 170 "
                            "REASON: violates commerce policy", "done")])
    cards = []
    assert P.step(store, it["id"], deps(m, cards)) == "repair"
    assert store.get(it["id"])["status"] != "listed" and "Facebook 审核没通过" in str(cards[-1][1])


@pytest.mark.parametrize("old,resend", [("succeeded", True), ("failed", True), (None, True),
                                        ("unknown", False), ("running", False), ("boom", False)])
def test_interrupted_photo_send_reads_old_receipt(store, old, resend):
    # Red if: interrupted after the photo send call but before saving the result, the next round resends under a new id without reading the old receipt — with an unknown receipt the chat gets two sets of photos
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
    m2 = Muse([("succeeded", ok_listing(), "done")])
    d = deps(m2)
    if old == "boom":
        def unreadable(rid):
            raise OSError("receipts.sqlite locked")
        d = P.Deps(**{**d.__dict__, "receipt": unreadable})
    else:
        d = P.Deps(**{**d.__dict__, "receipt": lambda rid: old if rid == first else None})
    got = P.step(store, it["id"], d)
    if resend:
        assert got == "done" and m2.photos[0][0] != first
    else:
        assert got == "repair" and not m2.photos and not m2.said and "可能已经发出一份图" in pub(store, it["id"])["reason"]


def test_receipt_not_wired_counts_as_unreadable(store):
    # Red if: a machine that cannot read receipts resends as "definitely not sent"
    assert "读不了" in P._photo_receipt_problem(P.Deps(chat=None, peek=None, push_photos=None, send_card=None), "idle-ph-x-0")


def test_status_reply_missed_is_peeked_next_round(store):
    # Red if: the status question got no full reply (unfinished / unmatched) and the next round only re-asks an hour later; Muse's later link is never read
    clock, m, cards = [NOW], Muse(peeks=[{"found": True, "status": "done", "reply": "STATUS: LIVE " +
                                          ok_listing().removeprefix("Published. ")}]), []
    it = in_review(store, m, cards, clock)
    clock[0] = NOW + P.REVIEW_GAP + timedelta(minutes=1)
    m.replies.append(("succeeded", "Let me check", "streaming"))
    assert P.step(store, it["id"], deps(m, cards, now=lambda: clock[0])) == "in_review"
    assert pub(store, it["id"])["status_text"]
    clock[0] += timedelta(minutes=15)                                             # next round (before the interval) looks at that reply first
    asks = sum(r.startswith("idle-st-") for r, _ in m.said)
    assert P.step(store, it["id"], deps(m, cards, now=lambda: clock[0])) == "done"
    assert sum(r.startswith("idle-st-") for r, _ in m.said) == asks and len(m.peeked) == 1
    assert pub(store, it["id"])["listing"]["url"] == LINK


def test_real_deps_read_local_receipts_and_default_to_pg(monkeypatch):
    # Red if: real Deps cannot read receipts (every interrupted photo send goes to Alex) / reads something other than this machine's executor receipts; default checkpoints are not NAS PG
    from gideon.idle import cli as C
    seen = []

    class Rec:
        status = "unknown"

    class Receipts:
        def get(self, rid):
            seen.append(rid)
            return Rec() if rid == "idle-ph-k-0" else None
    monkeypatch.setattr("gideon.core.store.Store", Receipts)
    d = C.publish_deps(True)
    assert d.receipt("idle-ph-k-0") == "unknown" and d.receipt("idle-ph-k-1") is None and seen == ["idle-ph-k-0", "idle-ph-k-1"]
    opened = []
    monkeypatch.setattr(FG, "pg_checkpointer", lambda flow: opened.append(flow) or contextlib.nullcontext("pg"))
    with d.checkpoints(P.FLOW) as cp:
        assert cp == "pg" and opened == ["idle-publish"]


# ---------- dev-review round 1 ----------
def test_waiting_for_alex_does_not_grow_checkpoints(store, checkpoints):
    # Red if: while waiting for Alex the thread is woken every round with no DB change, writing checkpoints for nothing (an untapped manual grows forever)
    it = approved(store, price_cad=None)
    assert P.step(store, it["id"], deps(Muse())) == "repair"
    cfg = FG.thread_config(P.FLOW, pub(store, it["id"])["key"])
    n = len(list(checkpoints.list(cfg)))
    for _ in range(3):
        assert P.step(store, it["id"], deps(Muse())) == "repair"
    assert len(list(checkpoints.list(cfg))) == n


def test_sweep_ends_thread_of_item_withdrawn_while_parked(store, checkpoints):
    # Red if: an item withdrawn / sold mid-publish leaves its thread interrupted forever (tick only lists publishing items, nobody wakes it)
    a = approved(store)
    ma = Muse([("succeeded", "VERDICT: OK", "done"), ("succeeded", "Waiting for your approval.", "approval")])
    assert P.step(store, a["id"], deps(ma)) == "await_link"
    b = approved(store, price_cad=None)
    assert P.step(store, b["id"], deps(Muse())) == "repair"
    keys = {x["id"]: pub(store, x["id"])["key"] for x in (a, b)}
    for x in (a, b):
        row = store.get(x["id"])
        store.transition(x["id"], "withdrawn", expect=row["status"], expect_rev=row["rev"])
    assert checkpoints.open_threads(P.FLOW) == sorted(f"{P.FLOW}:{k}" for k in keys.values())
    c = approved(store, price_cad=None)                  # one item needs advancing, so checkpoints are opened this round (opened anyway if none: to sweep parked threads)
    P.tick(store, deps(Muse()))
    assert all(checkpoints.status(f"{P.FLOW}:{k}") == "done" for k in keys.values())
    assert checkpoints.open_threads(P.FLOW) == [f"{P.FLOW}:{pub(store, c['id'])['key']}"]


def test_sweep_runs_even_with_nothing_to_step(store, checkpoints):
    # Red if: checkpoints are not opened when nothing needs advancing, so the withdrawn item's thread waits for the next publish to wrap up
    it = approved(store, price_cad=None)
    assert P.step(store, it["id"], deps(Muse())) == "repair"
    row = store.get(it["id"])
    store.transition(it["id"], "withdrawn", expect=row["status"], expect_rev=row["rev"])
    assert P.tick(store, deps(Muse())) == {} and checkpoints.open_threads(P.FLOW) == []


def test_superseded_thread_stopped_mid_node_ends(store, checkpoints):
    # Red if: the old publish thread stopped inside a node (Conflict / crash), and resumed after being superseded it parks again without acting and never ends
    from gideon.idle.store import Conflict
    it = approved(store)

    def clash(_it):
        raise Conflict("buttons tapped at once")
    assert P.step(store, it["id"], deps(Muse(), photos=clash)) == "conflict"
    old = pub(store, it["id"])["key"]
    assert checkpoints.status(f"{P.FLOW}:{old}") == "running"
    row = store.get(it["id"])
    store.transition(it["id"], "revising", expect="reviewing", expect_rev=row["rev"])
    store.transition(it["id"], "drafted", expect="revising")
    store.transition(it["id"], "approved", expect="drafted")
    m = Muse([("succeeded", "VERDICT: OK", "done"), ("succeeded", ok_listing(), "done")])
    assert P.step(store, it["id"], deps(m)) == "done"
    assert checkpoints.status(f"{P.FLOW}:{old}") == "done"


def test_status_peek_that_reads_reply_does_not_reask_same_round(store):
    # Red if: peek read a full reply (still under review) and the interval passed, yet the same round asks again (phone touched for nothing, one more message)
    clock, m, cards = [NOW], Muse(peeks=[{"found": True, "status": "done", "reply": "STATUS: IN_REVIEW"}]), []
    it = in_review(store, m, cards, clock)
    clock[0] = NOW + P.REVIEW_GAP + timedelta(minutes=1)
    m.replies.append(("succeeded", "Let me check", "streaming"))
    assert P.step(store, it["id"], deps(m, cards, now=lambda: clock[0])) == "in_review"
    asks = sum(r.startswith("idle-st-") for r, _ in m.said)
    clock[0] += P.REVIEW_GAP + timedelta(minutes=1)
    assert P.step(store, it["id"], deps(m, cards, now=lambda: clock[0])) == "in_review"
    assert sum(r.startswith("idle-st-") for r, _ in m.said) == asks and len(m.peeked) == 1
    assert not pub(store, it["id"]).get("status_text")


# ---------- dev-review round 2 ----------
def test_listed_thread_crashed_after_card_is_swept(store, checkpoints, monkeypatch):
    # Red if: listed normally and the card sent (notice cleared), then the process crashes and the thread stays running at tell: listed is not stepped again and _sweep
    # skips it as "still owned by this item", so it is never cleared
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done"), ("succeeded", ok_listing(), "done")])
    real = P.Round.after_tell

    def crash(s):
        raise KeyboardInterrupt
    monkeypatch.setattr(P.Round, "after_tell", staticmethod(crash))
    with pytest.raises(KeyboardInterrupt):
        P.step(store, it["id"], deps(m))
    monkeypatch.setattr(P.Round, "after_tell", staticmethod(real))
    key = pub(store, it["id"])["key"]
    assert store.get(it["id"])["status"] == "listed" and not pub(store, it["id"]).get("notice")
    assert checkpoints.status(f"{P.FLOW}:{key}") == "running"
    assert P.tick(store, deps(Muse())) == {}
    assert checkpoints.status(f"{P.FLOW}:{key}") == "done" and len(m.said) == 2


def test_sweep_corrects_registry_of_finished_thread(store, checkpoints):
    # Red if: checkpoints finished but the record was not marked done (last bookkeeping failed) — every sweep wakes it without correcting, never cleared
    it = approved(store)
    m = Muse([("succeeded", "VERDICT: OK", "done"), ("succeeded", ok_listing(), "done")])
    assert P.step(store, it["id"], deps(m)) == "done"
    tid = f"{P.FLOW}:{pub(store, it['id'])['key']}"
    checkpoints.mark(tid, "interrupted", None)
    P.tick(store, deps(Muse()))
    assert checkpoints.status(tid) == "done" and checkpoints.open_threads(P.FLOW) == []


def test_checkpoint_down_still_sends_pending_cards(store):
    # Red if: with the checkpoint DB unreachable pending cards (listed / needs repair / unknown) are not sent either, Alex never hears
    it = approved(store, price_cad=None)
    cards = []
    assert P.step(store, it["id"], deps(Muse(), cards, send=lambda card, key: "")) == "repair"
    assert pub(store, it["id"]).get("notice")

    @contextlib.contextmanager
    def down(flow):
        raise FG.FlowError("连不上")
        yield
    out = P.tick(store, P.Deps(**{**deps(Muse(), cards).__dict__, "checkpoints": down}))
    assert out == {"checkpoint": "error:FlowError"}
    assert len(cards) == 1 and "我记了修复单" in str(cards[0][1]) and not pub(store, it["id"]).get("notice")
