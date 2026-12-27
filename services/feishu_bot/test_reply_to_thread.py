# -*- coding: utf-8 -*-
"""The Feishu bot hands this turn's thread to the executor: a live search started by deals.search replies in the thread where Alex asked.

Red if: the model calls deals.search (via ConfirmGate) / Qwen is down and code falls back to the deals DB, and the executor gets no origin; group chats carry it too;
he says "DM me" explicitly and it is still carried; an executor that does not accept origin is forced the parameter. Fixtures reuse test_bot (fake model / executor / Feishu, no network)."""
from __future__ import annotations

import importlib

from feishu_bot import bot as B
from gideon.core.executor import Outcome
from gideon.core.store import Receipt
from gideon.deals import gate as G
from gideon.gateway.llm import LLMUnavailable

_tb = importlib.import_module("feishu_bot.test_bot")
_td = importlib.import_module("feishu_bot.test_deals_bot")
FakeLlm, FakeEx, FakeFs, ev, call, reg = _tb.FakeLlm, _tb.FakeEx, _tb.FakeFs, _tb.ev, _tb.call, _tb.reg
Q = "商白的西南航空怎么撸出来"


class OriginEx(FakeEx):
    """Fake executor that accepts origin (the real Executor is marked accepts_origin): records the origin of every deals.search."""
    accepts_origin = True

    def __init__(self, reg):
        super().__init__(reg)
        self.origins = []

    def execute(self, cid, args, *, principal_kind, principal_id, request_id=None, origin=None):
        if cid != G.CAP:
            return super().execute(cid, args, principal_kind=principal_kind, principal_id=principal_id, request_id=request_id)
        self.origins.append(origin)
        rec = Receipt(request_id or "", cid, "read", args, principal_kind, principal_id, "succeeded", "", "", result=_td.RES)
        return Outcome("succeeded", cid, "ok", receipt=rec)


WANT = {"bot": "elsa", "message_id": "om_q", "thread_id": "omt_1", "root_id": "om_root", "chat_id": "oc_p2p"}


def _ev(text=Q, **kw):
    return ev(text, mid="om_q", chat_id="oc_p2p", **kw)


def test_model_tool_call_carries_topic(reg, tmp_path):
    # The model loses origin calling deals.search via ConfirmGate → red (live-search results open a new DM)
    ex = OriginEx(reg)
    llm = FakeLlm(call(G.TOOL, {"query": "西南航空 Southwest 商白"}), {"content": _td.PLAIN_FAIL})
    B.handle_event(_ev(), fs=FakeFs(), reg=reg, executor=ex, llm_factory=lambda: llm, state=tmp_path)
    assert ex.origins and all(o == WANT for o in ex.origins)


def test_code_fallback_when_qwen_down_carries_topic(reg, tmp_path):
    # The Qwen-down code fallback path to the deals DB (deals_down) carries no thread → red
    ex = OriginEx(reg)

    def down():
        raise LLMUnavailable("qwen down")
    tag = B.handle_event(_ev("Rogers 有什么 iPhone offer"), fs=FakeFs(), reg=reg, executor=ex, llm_factory=down, state=tmp_path)
    assert tag == "fallback-deals" and ex.origins == [WANT]


def test_explicit_dm_request_drops_topic(reg, tmp_path):
    # He says "DM me when done" and it still replies in the thread → red
    ex = OriginEx(reg)

    def down():
        raise LLMUnavailable("qwen down")
    B.handle_event(_ev("Rogers 有什么 iPhone offer,搜完私信我"), fs=FakeFs(), reg=reg, executor=ex, llm_factory=down, state=tmp_path)
    assert ex.origins == [{"bot": "elsa", "dm": True}]


def test_old_executor_without_origin_still_works(reg, tmp_path):
    # An executor that does not accept origin (old fake / other wrapper) is broken by the forced parameter → red
    ex = _td.DealsEx(reg)

    def down():
        raise LLMUnavailable("qwen down")
    tag = B.handle_event(_ev("Rogers 有什么 iPhone offer"), fs=FakeFs(), reg=reg, executor=ex, llm_factory=down, state=tmp_path)
    assert tag == "fallback-deals"


def test_burst_keeps_last_receive_time():
    # Merged batch keeps only the earliest time, so result routing is ordered by the first message (the final "DM me" is overridden) → red
    from feishu_bot import burst as BU
    m = BU.merge_events([{"message_id": "om_a", "text": "a", "recv_ts": 1.0}, {"message_id": "om_b", "text": "私信我", "recv_ts": 5.0}])
    assert m["recv_ts"] == 1.0 and m["last_recv_ts"] == 5.0
