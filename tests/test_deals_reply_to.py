# -*- coding: utf-8 -*-
"""Live deals search results return to the original topic.

deals.search takes the topic of Alex's message from the executor ctx.origin → the job record deals/live/<job id>.json stores `reply_to` → the background job (30 min max)
sends it with the push when done (notify.owner_push replies, see test_notify_reply_to).
Red if: ctx has a topic but the job record does not; while the same question runs he asks from another topic and results still go to the old one; a job already pushing gets retargeted;
the background push lacks reply_to / forces an empty argument without a topic (breaks old push stubs); after a full 30 min it reads a record not re-read under the lock.
"""
from __future__ import annotations

from datetime import timedelta

from tests.test_deals_live import J, L, NOW, Net, Q1123, STAR, Spawn, quiet, tag, CSR, STUBHUB

ORIGIN = {"bot": "elsa", "message_id": "om_alex_q", "thread_id": "omt_topic", "root_id": "om_root", "chat_id": "oc_p2p"}
EMPTY = {"routed": "index", "offers": [], "inactive": [], "nodes": []}


class Push:
    """Push stub: accepts reply_to (new signature)."""

    def __init__(self):
        self.sent = []

    def __call__(self, title, body, rid, reply_to=None):
        self.sent.append((rid, reply_to))
        return "succeeded"


class OldPush:
    """Old-signature push stub (three positional args only): without a topic run_job ⛔ must not break it with extra args."""

    def __init__(self):
        self.sent = []

    def __call__(self, title, body, rid):
        self.sent.append(rid)
        return "succeeded"


def _start(st, origin=ORIGIN, q=Q1123, at=NOW, sp=None):
    return L.start(q, EMPTY, actor="alex", principal="feishu:ou_alex", now=at, store=st, spawn=sp or Spawn(), reply_to=origin)


def _run(st, job, push, clock=lambda: NOW):
    net = Net({tag("csr"): CSR, tag("stubhub"): STUBHUB})
    return J.run_job(st, job, fetch=net.fetch, search=net.search, push=push, load_star=lambda _sid: STAR,
                     clock=clock, sleep=lambda s: None, log=quiet)


def test_record_keeps_topic_and_job_pushes_back_into_it(tmp_path):
    # job record lacks the topic / push lacks the topic → red
    st = L.Store(tmp_path / "live")
    v = _start(st)
    assert v["state"] == "started" and st.load(v["job"])["reply_to"] == ORIGIN
    push = Push()
    assert _run(st, v["job"], push) == 0
    assert push.sent == [(f"deals-live-{v['job']}", ORIGIN)]


def test_no_topic_keeps_old_dm_path(tmp_path):
    # reply_to forced without a topic (group chat / "DM me" / CLI), breaking old push stubs → red
    st = L.Store(tmp_path / "live")
    v = _start(st, origin=None)
    assert "reply_to" not in st.load(v["job"])
    push = OldPush()
    assert _run(st, v["job"], push) == 0 and push.sent == [f"deals-live-{v['job']}"]


def test_garbage_origin_not_recorded(tmp_path):
    st = L.Store(tmp_path / "live")
    v = _start(st, origin={"bot": "elsa", "message_id": "../../x"})
    assert "reply_to" not in st.load(v["job"])


def test_same_question_asked_again_in_new_topic_moves_result_there(tmp_path):
    # same question still running, asked again in another topic: result still goes to the old topic (he waits in the new one) → red; no second job started
    st, sp = L.Store(tmp_path / "live"), Spawn()
    v = _start(st, sp=sp)
    new = {**ORIGIN, "message_id": "om_alex_q2", "thread_id": "omt_topic2"}
    v2 = _start(st, origin=new, q="Chase CSR StubHub credit 怎么撸", at=NOW + timedelta(seconds=20), sp=sp)
    assert v2["state"] == "running" and len(sp.jobs) == 1
    assert st.load(v["job"])["reply_to"] == new
    push = Push()
    _run(st, v["job"], push, clock=lambda: NOW + timedelta(seconds=30))
    assert push.sent[0][1] == new


def test_explicit_dm_request_moves_running_job_back_to_dm(tmp_path):
    # same question still running, he says "DM me": result still goes to the old topic → red (review round 1)
    st, sp = L.Store(tmp_path / "live"), Spawn()
    v = _start(st, sp=sp)
    _start(st, origin={"bot": "elsa", "dm": True}, q="Chase CSR StubHub credit 怎么撸", at=NOW + timedelta(seconds=20), sp=sp)   # "私信我" (DM me) is in the dm flag
    assert "reply_to" not in st.load(v["job"]) and len(sp.jobs) == 1


def test_in_thread_answer_says_topic_not_dm():
    # result goes back to the topic but the reply still says "wait for my DM / DMed you" → red; a model-written "私信你" must be rejected by the exit gate too (review round 1)
    from gideon.deals import gate as G
    for state in ("started", "running", "done", "unsure"):
        v = {"state": state, "leads": 3, "minutes_ago": 5, "in_thread": True}
        _short, body, todo = G.live_text(v)
        text = f"{body}\n{todo}"
        assert "私信" not in text, (state, text)
        need, ban = G.LIVE_SAY[G._live_state(v)]
        assert need.search(text) and not ban.search(text), (state, text)
        _s, old, otodo = G.live_text({**v, "in_thread": False})
        assert "私信" in old + otodo                 # without a topic it still says DM
    assert G.DM_SAY_RE.search("搜完私信你") and not G.DM_SAY_RE.search("别私信我")


def test_view_marks_in_thread(tmp_path):
    st = L.Store(tmp_path / "live")
    assert _start(st)["in_thread"] is True
    assert "in_thread" not in _start(L.Store(tmp_path / "l2"), origin=None)


def test_replayed_older_message_does_not_override_later_choice(tmp_path):
    # the earlier message (replay / late delivery) processed later reverts the topic / DM he chose afterwards → red (round 2)
    st, sp = L.Store(tmp_path / "live"), Spawn()
    v = _start(st, origin={**ORIGIN, "ts": 200.0}, sp=sp)
    _start(st, origin={**ORIGIN, "message_id": "om_old", "thread_id": "omt_old", "ts": 100.0},
           q="Chase CSR StubHub credit 怎么撸", at=NOW + timedelta(seconds=20), sp=sp)
    assert st.load(v["job"])["reply_to"]["message_id"] == "om_alex_q"
    _start(st, origin={"bot": "elsa", "dm": True, "ts": 300.0}, q="Chase CSR StubHub credit 怎么撸", at=NOW + timedelta(seconds=25), sp=sp)
    assert "reply_to" not in st.load(v["job"])
    _start(st, origin={**ORIGIN, "ts": 250.0}, q="Chase CSR StubHub credit 怎么撸", at=NOW + timedelta(seconds=30), sp=sp)
    assert "reply_to" not in st.load(v["job"])


def test_dm_started_job_not_pulled_back_by_older_topic(tmp_path):
    # a new job started by "私信我" has no timestamp and an older topic message arriving late turns it back into the topic → red (round 3)
    st, sp = L.Store(tmp_path / "live"), Spawn()
    v = _start(st, origin={"bot": "elsa", "dm": True, "ts": 300.0}, sp=sp)
    _start(st, origin={**ORIGIN, "ts": 100.0}, q="Chase CSR StubHub credit 怎么撸", at=NOW + timedelta(seconds=20), sp=sp)
    assert "reply_to" not in st.load(v["job"]) and len(sp.jobs) == 1


def test_gate_where_must_match():
    # result fell back to DM / is in another topic but the reply saying "已发在这个话题里" passes the exit gate → red (round 3)
    from gideon.deals import gate as G
    # DM case: "the original post was in the forum thread" is not a wrong destination (re-review round 3, low)
    assert not G.WHERE_BAN["dm"].search("结果已私信你,原帖发在论坛的讨论话题里")
    for where, ok, bad in (({}, "已私信你", "已发在这个话题里"), ({}, "已私信你", "已发在这个会话里"), ({"in_thread": True}, "已发在这个话题里", "已发在你之前问的那个话题里"),
                           ({"other_topic": True}, "已发在你之前问的那个话题里", "已发在这个话题里")):
        lv = {"state": "done", "leads": 2, **where}
        assert not G.WHERE_BAN["here" if lv.get("in_thread") else "other" if lv.get("other_topic") else "dm"].search(ok)
        assert G.WHERE_BAN["here" if lv.get("in_thread") else "other" if lv.get("other_topic") else "dm"].search(bad)
        res = {"routed": "index", "offers": [], "inactive": [], "nodes": [], "live": lv}
        res["answer"] = G.render(res)
        ctx = G.ctx_of(res, Q1123)
        assert G.problem(res["answer"], ctx) is None, (where, res["answer"], G.problem(res["answer"], ctx))
        swapped = res["answer"].replace(ok, bad)
        assert swapped != res["answer"] and G.problem(swapped, ctx) is not None, where


def test_view_where_here_other_dm(tmp_path):
    # asked in topic B about a job already pushing / pushed to topic A and told "sent in this topic"; rejected reply fell back to DM but still said topic → red (round 2)
    rec = {"job": "j", "reply_to": ORIGIN, "started_at": NOW.isoformat()}
    b = {**ORIGIN, "message_id": "om_b", "thread_id": "omt_b"}
    assert L.where_to("running", rec, ORIGIN) == "here" and L.where_to("done", rec, {**ORIGIN, "message_id": "om_q3"}) == "here"
    assert L.where_to("running", rec, b) == "other" and L.where_to("done", rec, None) == "other"
    assert L.where_to("done", {**rec, "delivered_via": "dm"}, ORIGIN) == "dm" and L.where_to("done", {}, ORIGIN) == "dm"
    from gideon.deals import gate as G
    _s, body, todo = G.live_text({"state": "done", "leads": 2, "other_topic": True})
    assert "之前问的那个话题" in body + todo and "私信" not in body + todo


def test_job_records_actual_delivery(tmp_path):
    # push fell back to DM without recording the destination → later replies say it went to the topic → red (round 2)
    st = L.Store(tmp_path / "live")
    v = _start(st)
    assert _run(st, v["job"], lambda t, b, rid, reply_to=None: ("succeeded", "dm")) == 0
    r = st.load(v["job"])
    assert r["push"] == "succeeded" and r["delivered_via"] == "dm"


def test_real_push_reports_where_it_went(monkeypatch):
    from gideon import notifyclient
    seen = {}

    def fake(title, body, cat, rid, *, result=None, reply_to=None, **kw):
        seen["reply_to"] = reply_to
        result.update({"deliveries": [{"via": "thread" if reply_to else "dm"}]})
        return "succeeded"
    monkeypatch.setattr(notifyclient, "push", fake)
    push = J._real_push(False)
    assert push("t", "b", "r", reply_to=ORIGIN) == ("succeeded", "thread") and seen["reply_to"] == ORIGIN
    assert push("t", "b", "r") == "succeeded"

    def deduped(title, body, cat, rid, *, result=None, reply_to=None, **kw):
        result.update({"ok": True, "deduped": True, "message_ids": ["om_r1"]})
        return "succeeded"
    monkeypatch.setattr(notifyclient, "push", deduped)
    # a same-topic same-text dedup hit = the result is in the topic, recorded as DM → red (round 3)
    assert J._real_push(False)("t", "b", "r", reply_to=ORIGIN) == ("unknown", "unknown")     # the previous one was unconfirmed and left no destination: both recorded as unknown

    def deduped_ok(title, body, cat, rid, *, result=None, reply_to=None, **kw):
        result.update({"ok": True, "deduped": True, "dedup_status": "succeeded", "dedup_via": "thread"})
        return "succeeded"
    monkeypatch.setattr(notifyclient, "push", deduped_ok)
    assert J._real_push(False)("t", "b", "r", reply_to=ORIGIN) == ("succeeded", "thread")

    def deduped_dm(title, body, cat, rid, *, result=None, reply_to=None, **kw):
        result.update({"ok": True, "deduped": True, "dedup_status": "succeeded", "dedup_via": "dm"})
        return "succeeded"
    monkeypatch.setattr(notifyclient, "push", deduped_dm)
    # hit the previous same-text DM but recorded as sent in the topic → red (re-review round 3)
    assert J._real_push(False)("t", "b", "r", reply_to=ORIGIN) == ("succeeded", "dm")

    def timeout(title, body, cat, rid, *, result=None, reply_to=None, **kw):
        return "unknown"                     # reply timed out: the executor returns only unknown, no delivery list
    monkeypatch.setattr(notifyclient, "push", timeout)
    # unknown destination recorded as DM (he waits for a DM never sent) → red (re-review round 2)
    assert J._real_push(False)("t", "b", "r", reply_to=ORIGIN) == ("unknown", "unknown")


def test_pushing_job_is_not_retargeted(tmp_path):
    # a job already pushing is retargeted (push args disagree with the record) → red
    st = L.Store(tmp_path / "live")
    v = _start(st)
    rec = st.load(v["job"])
    rec.update(status="pushing", claimed_at=NOW.isoformat(), pid=1)
    st.save(rec)
    v2 = _start(st, origin={**ORIGIN, "message_id": "om_other"}, at=NOW + timedelta(seconds=20))
    assert v2["state"] == "running" and st.load(v["job"])["reply_to"] == ORIGIN


def test_long_job_still_uses_topic_at_push_time(tmp_path):
    # the job pushes after almost 30 min (within RUNNING_MAX_S): still the original topic. Push not reading the record re-read under the begin_push lock → red
    st = L.Store(tmp_path / "live")
    v = _start(st)
    ticks = iter([NOW, NOW + timedelta(seconds=L.RUNNING_MAX_S - 60), NOW + timedelta(seconds=L.RUNNING_MAX_S - 30)])
    push = Push()
    assert _run(st, v["job"], push, clock=lambda: next(ticks, NOW + timedelta(seconds=L.RUNNING_MAX_S - 10))) == 0
    assert push.sent and push.sent[0][1] == ORIGIN


def test_connector_passes_ctx_origin(monkeypatch):
    # deals.search not handing the executor ctx.origin to the live search → red
    from types import SimpleNamespace as N
    from gideon.connectors import deals as CD
    got = {}
    monkeypatch.setattr(L, "start", lambda *a, **kw: got.update(kw) or {"state": "started"})
    CD._live(Q1123, EMPTY, N(actor="alex", principal="feishu:ou_w", origin=ORIGIN), NOW, None, None)
    assert got["reply_to"] == ORIGIN
    got.clear()
    CD._live(Q1123, EMPTY, N(actor="alex", principal="feishu:ou_w"), NOW, None, None)     # old ctx lacks this attribute
    assert got["reply_to"] is None


def test_gate_rejects_dm_promise_when_result_goes_to_topic():
    # result goes back to the topic but a model answer saying "搜完私信你" passes the exit gate → red; the code-built topic wording passes
    from gideon.deals import gate as G
    res = {"routed": "index", "offers": [], "inactive": [], "nodes": [], "live": {"state": "started", "in_thread": True}}
    res["answer"] = G.render(res)
    ctx = G.ctx_of(res, Q1123)
    assert "这个话题" in res["answer"] and G.problem(res["answer"], ctx) is None, G.problem(res["answer"], ctx)
    bad = res["answer"].replace("发在这个话题里", "私信你")
    assert bad != res["answer"] and G.problem(bad, ctx) is not None
