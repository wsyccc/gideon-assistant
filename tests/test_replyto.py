# -*- coding: utf-8 -*-
"""Origin topic (bl-5f2d4c77): the topic of a Feishu bot turn → executor ctx.origin → recorded by capabilities that start background tasks, so results return to it.

Red if: a group chat also carries the topic (deals go only to Alex, the family can see the group); an explicit "DM me" still replies in the topic, or "don't DM me" switches to DM;
an unrecognized id is spliced into the API path; the wrapper forces the argument on executors that don't accept origin (test doubles / MagicMock get broken); executor ctx lacks origin,
or origin enters the parameter hash (replaying the same request from another topic counts as a different one); read-back accepts only thread_id and misses replies under the topic root.
"""
from __future__ import annotations

from types import SimpleNamespace as N
from unittest import mock

import pytest

from gideon import replyto as RT

EV = {"message_id": "om_q1", "chat_type": "p2p", "thread_id": "omt_t1", "root_id": "om_root", "chat_id": "oc_c1",
      "text": "商白的西南航空怎么撸出来"}


def test_from_event_p2p_keeps_topic():
    assert RT.from_event(EV, "elsa") == {"bot": "elsa", "message_id": "om_q1", "thread_id": "omt_t1", "root_id": "om_root",
                                          "chat_id": "oc_c1"}


def test_from_event_group_is_none():
    # group chat also carrying the topic → red
    assert RT.from_event({**EV, "chat_type": "group"}, "elsa") is None


@pytest.mark.parametrize("text,dm", [("搜完私信我", True), ("单独发我", True), ("发我私信吧", True), ("发私信给我", True),
                                     ("别私信我,就回这里", False), ("不要单独发我", False), ("不需要私信我,回这里就好", False), ("商家会发私信通知吗", False),
                                     ("别私信我\n改一下,搜完私信我", True), ("私信我。算了别私信我", False),
                                     ("不要\n再私信我,结果回这里", False),
                                     ("为啥不发到这个会话里 为啥发到外面了", False), ("商白的西南航空怎么撸出来", False)])
def test_wants_dm_only_when_explicit(text, dm):
    # switch to DM only on an explicit request (acceptance ③); a negated sentence treated as asking for DM → red
    assert RT.wants_dm(text) is dm
    got = RT.from_event({**EV, "text": text}, "elsa")
    assert RT.is_dm(got) is dm and (got == {"bot": "elsa", "dm": True} if dm else got["message_id"] == "om_q1")
    assert RT.clean(got) is None if dm else RT.clean(got) == got


@pytest.mark.parametrize("raw", [None, "", "{bad", [], {"bot": "elsa"}, {"bot": "elsa", "message_id": "../x"},
                                 {"bot": "sam", "message_id": "om_1"}, {"bot": "elsa", "message_id": "om_1/../../chats"}])
def test_clean_rejects_garbage(raw):
    assert RT.clean(raw) is None


def test_from_event_keeps_receive_time_and_same_topic():
    o = RT.from_event({**EV, "recv_ts": 1765000000.5}, "elsa")
    assert o["ts"] == 1765000000.5 and RT.when(o) == 1765000000.5
    assert RT.from_event({**EV, "text": "私信我", "recv_ts": 5.0}, "elsa") == {"bot": "elsa", "dm": True, "ts": 5.0}
    # same topic with another message as anchor is still the same place; without a thread id compare message ids
    assert RT.same_topic(o, {**o, "message_id": "om_q2"}) and not RT.same_topic(o, {**o, "thread_id": "omt_t2"})
    assert RT.same_topic({"bot": "elsa", "message_id": "om_1"}, {"bot": "elsa", "message_id": "om_1"})
    assert not RT.same_topic(None, o)
    # first question had no topic yet (no thread id), the follow-up's root points to it: same place (dev-review round 3)
    assert RT.same_topic({"bot": "elsa", "message_id": "om_first"}, {"bot": "elsa", "message_id": "om_f2", "root_id": "om_first"})
    assert not RT.same_topic({"bot": "elsa", "message_id": "om_a"}, {"bot": "elsa", "message_id": "om_b", "root_id": "om_c"})
    # merged batch uses the time of the last message (dev-review round 3)
    assert RT.from_event({**EV, "recv_ts": 1.0, "last_recv_ts": 9.0}, "elsa")["ts"] == 9.0


def test_clean_drops_bad_optional_ids_and_accepts_json():
    got = RT.clean('{"bot": "system", "message_id": "om_1", "thread_id": "x/../y", "root_id": "om_2", "chat_id": "oc_3"}')
    assert got == {"bot": "system", "message_id": "om_1", "root_id": "om_2", "chat_id": "oc_3"}


class _Ex:
    accepts_origin = True

    def __init__(self):
        self.reg, self.calls = "REG", []

    def execute(self, cap, params, **kw):
        self.calls.append(kw)
        return "out"


def test_with_origin_passes_origin_and_forwards_attrs():
    ex = _Ex()
    w = RT.WithOrigin(ex, {"bot": "elsa", "message_id": "om_1"})
    assert w.execute("deals.search", {}, principal_kind="feishu", principal_id="ou") == "out"
    assert ex.calls == [{"principal_kind": "feishu", "principal_id": "ou", "origin": {"bot": "elsa", "message_id": "om_1"}}]
    assert w.reg == "REG"


def test_with_origin_leaves_unaware_executors_alone():
    # argument forced on those not accepting origin (test doubles; MagicMock attributes are always truthy) → red
    m = mock.MagicMock()
    RT.WithOrigin(m, {"bot": "elsa", "message_id": "om_1"}).execute("x", {}, principal_kind="k", principal_id="p")
    m.execute.assert_called_once_with("x", {}, principal_kind="k", principal_id="p")
    ex = _Ex()
    RT.WithOrigin(ex, None).execute("x", {})
    assert ex.calls == [{}]


@pytest.mark.parametrize("raw,want", [
    ({"thread_id": "omt_t1", "parent_id": "om_z", "root_id": "om_z"}, "ok"),
    ({"thread_id": "", "parent_id": "om_q1", "root_id": "om_q1"}, "ok"),        # read-back without thread id: reply hangs under the original
    ({"thread_id": "omt_zz", "parent_id": "om_z", "root_id": "om_z"}, "not-in-thread"),
    # when thread ids mismatch, ⛔ build an ok from parent / root (dev-review round 1)
    ({"thread_id": "omt_zz", "parent_id": "om_q1", "root_id": "om_q1"}, "not-in-thread"),
    ({"thread_id": "omt_t1", "chat_id": "oc_other"}, "wrong-chat"),
    (None, "missing"), ({"deleted": True}, "deleted")])
def test_read_back(raw, want):
    fs = N(get_message_raw=lambda mid: raw)
    assert RT.read_back(fs, "om_r1", {"bot": "elsa", "message_id": "om_q1", "thread_id": "omt_t1", "chat_id": "oc_c1"}) == want


ANCHOR = {"message_id": "om_q1", "chat_id": "oc_c1", "sender": {"id": "ou_alex", "id_type": "open_id"}}


@pytest.mark.parametrize("raw,mode,want", [
    (ANCHOR, "p2p", ""),
    ({**ANCHOR, "sender": {"id": "ou_sam"}}, "p2p", "not from the owner"),
    ({**ANCHOR, "chat_id": "oc_other"}, "p2p", "not in the recorded chat"),
    (ANCHOR, "group", "not in a 1:1 chat"),
    (None, "p2p", "is gone"),
    ({**ANCHOR, "deleted": True}, "p2p", "is gone")])
def test_check_anchor(raw, mode, want):
    # anyone can fill reply_to: replying in place when the original isn't from Alex in a 1:1 chat (result lands in a group / elsewhere) → red (dev-review round 1 high)
    fs = N(get_message_raw=lambda mid: raw, chat_mode=lambda c: mode)
    got = RT.check_anchor(fs, {"bot": "elsa", "message_id": "om_q1", "chat_id": "oc_c1"}, "ou_alex")
    assert (got == "") if not want else (want in got)


def test_check_anchor_read_errors_mean_no_reply():
    def boom(_):
        raise RuntimeError("network")
    assert "cannot read the original message" in RT.check_anchor(N(get_message_raw=boom), {"message_id": "om_q1"}, "ou_alex")
    fs = N(get_message_raw=lambda mid: ANCHOR, chat_mode=boom)
    assert "cannot read the chat type" in RT.check_anchor(fs, {"message_id": "om_q1"}, "ou_alex")
    assert "not from the owner" in RT.check_anchor(N(get_message_raw=lambda m: ANCHOR), {"message_id": "om_q1"}, "")


def test_read_back_error_does_not_raise():
    def boom(mid):
        raise RuntimeError("network")
    assert RT.read_back(N(get_message_raw=boom), "om_r1", {"message_id": "om_q1"}) == "error:RuntimeError"


def test_executor_puts_origin_on_ctx_and_not_in_params_hash(tmp_path):
    # ctx lacks origin / origin enters the parameter hash (replaying the same request_id from another topic is rejected) → red
    from gideon import config
    from gideon.core.executor import Executor
    from gideon.core.store import Store
    seen = []
    reg = config.load()
    cap = reg.capability("deals.search")
    ex = Executor(reg, Store(tmp_path / "r.db"), allow_any_host=True)
    with mock.patch("gideon.core.executor.resolve_handler", return_value=lambda p, ctx: seen.append(ctx.origin) or {"ok": 1}):
        o1 = ex.execute(cap.id, {"query": "西南 商白"}, principal_kind="cli", principal_id="alex", request_id="r-1",
                        origin={"bot": "elsa", "message_id": "om_1"})
        o2 = ex.execute(cap.id, {"query": "西南 商白"}, principal_kind="cli", principal_id="alex", request_id="r-1",
                        origin={"bot": "elsa", "message_id": "om_2"})
        ex.execute(cap.id, {"query": "西南"}, principal_kind="cli", principal_id="alex")
    assert seen == [{"bot": "elsa", "message_id": "om_1"}, None]
    assert o1.status == "succeeded" and o2.receipt.replayed is True
