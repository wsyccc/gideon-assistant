# -*- coding: utf-8 -*-
"""Feishu entry for "I logged in to X": routed to site_login only in Alex's DM, the source judged by local Qwen, run via executor login.capture (with request_id),
the reply assembled by code from the result, never carrying credential values. Fake executor / model / Feishu throughout (network sealed). Business rules: tests/test_sitelogin.py."""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from feishu_bot import bot as B
from gideon.sitelogin import bot as LB
from gideon.agents.runner import AgentResult
from gideon.core.executor import Outcome
from gideon.core.store import Receipt
from gideon.sitelogin import intent as INT
from gideon.sitelogin import sources as SRC

_tb = importlib.import_module("feishu_bot.test_bot")
FakeLlm, ev, run, FakeEx, FakeFs = _tb.FakeLlm, _tb.ev, _tb.run, _tb.FakeEx, _tb.FakeFs
reg = _tb.reg

Z = SRC.get("zsxq")
SAID = "知识星球登好了"
MSG = "知识星球接上了,登录到 2027-02-14 过期"
SECRET_LIKE = "tokA-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa_0001"


class Ex(FakeEx):
    def __init__(self, reg, status="succeeded", message="", result=None):
        super().__init__(reg)
        self.status, self.message, self.result = status, message, result if result is not None else {"message": MSG, "sha16": "ab" * 8}

    def execute(self, cid, args, *, principal_kind, principal_id, request_id=None):
        self.calls.append((cid, args, principal_kind, principal_id, request_id))
        rec = Receipt(request_id or "", cid, "write", args, principal_kind, principal_id, self.status, "", "", result=self.result)
        return Outcome(self.status, cid, self.message, receipt=rec)


# ---------------------------------------------------------------- loginbot.handle

def test_handle_runs_capture_for_the_recognised_source_with_stable_request_id():
    ex = Ex(None)
    t = LB.handle(SAID, "ctx", ex=ex, kind="feishu", sender="ou_alex", mid="om_1", actor_id="alex", which=lambda *a: "zsxq")
    assert t == MSG
    cid, args, kind, sender, rid = ex.calls[0]
    assert (cid, args, kind, sender) == ("login.capture", {"source": "zsxq"}, "feishu", "ou_alex") and rid == LB.rid("om_1", "zsxq")
    assert LB.rid("om_1", "zsxq") == LB.rid("om_1", "zsxq") != LB.rid("om_2", "zsxq")       # redelivery of the same message = same request_id


@pytest.mark.parametrize("who", ["sam", "mia", "", "Alex"])
def test_handle_only_alex_by_account(who):
    # Dropping "only the alex account" goes red: others (or one addressed like Alex) saying "I logged in" must not capture credentials
    ex = Ex(None)
    t = LB.handle(SAID, "", ex=ex, kind="feishu", sender="ou_x", mid="om_1", actor_id=who, which=lambda *a: "zsxq")
    assert ex.calls == [] and "只认 Alex" in t


def test_handle_unrecognised_source_does_nothing_and_lists_what_it_can_do():
    ex = Ex(None)
    for sid in (None, "none", "twitter"):
        t = LB.handle("我登录了推特", "", ex=ex, kind="feishu", sender="ou_w", mid="om_1", actor_id="alex", which=lambda *a, s=sid: s)
        assert ex.calls == [] and "知识星球" in t and "哪个网站" in t


@pytest.mark.parametrize("status,msg,must", [
    ("failed", "friday 的 ego 里没有 知识星球 的登录 cookie(没登录,或登到了别的号 / 别的站)", "没取成"),
    ("unknown", "", "没有自动重跑"),

    ("rejected", "知识星球 只在 server 上跑", "没办成"),
])
def test_handle_failure_replies_are_honest(status, msg, must):
    t = LB.handle(SAID, "", ex=Ex(None, status, msg, {}), kind="feishu", sender="ou_w", mid="om_1", actor_id="alex", which=lambda *a: "zsxq")
    assert must in t and "wx.zsxq.com" not in t.replace(Z.relogin_hint, "")
    if status == "failed":
        assert "微信扫码" in t and msg in t                 # no cookie found (not logged in / another account): say so honestly, and what to do


def test_unknown_reply_promises_background_readback_only_when_one_is_scheduled():
    class Pend(Ex):
        def execute(self, *a, **k):
            o = super().execute(*a, **k)
            o.pending = True
            return o
    t = LB.handle(SAID, "", ex=Pend(None, "unknown", "", {}), kind="feishu", sender="ou_w", mid="om_1", actor_id="alex", which=lambda *a: "zsxq")
    assert "后台会再读回" in t
    t2 = LB.handle(SAID, "", ex=Ex(None, "unknown", "", {}), kind="feishu", sender="ou_w", mid="om_1", actor_id="alex", which=lambda *a: "zsxq")
    assert "后台会再读回" not in t2 and "没有自动重跑" in t2           # no readback scheduled: no promise, say clearly what to do


def test_superseded_while_recognising_source_does_nothing_and_returns_none():
    # Voided by a newer message in the same thread while judging the source: ⛔ do not act (the new batch redoes it); red if removing this check lets the old batch write
    ex = Ex(None)
    assert LB.handle(SAID, "", ex=ex, kind="feishu", sender="ou_w", mid="om_1", actor_id="alex", which=lambda *a: "zsxq",
                     superseded=lambda: True) is None and ex.calls == []


def test_handle_never_includes_secret_value_even_if_result_had_one():
    # The reply uses only result["message"]; even if the executor result wrongly carried a value field, it is not put in the reply
    t = LB.handle(SAID, "", ex=Ex(None, result={"message": MSG, "value": SECRET_LIKE}), kind="feishu", sender="ou_w", mid="om_1",
                  actor_id="alex", which=lambda *a: "zsxq")
    assert SECRET_LIKE not in t and t == MSG


# ---------------------------------------------------------------- full Feishu chain: routing → site_login

def route(actions):
    seen = []

    def r(task):
        seen.append(task)
        return AgentResult(ok=True, data={"actions": actions})
    r.seen = seen
    return r


def test_bot_routes_login_phrase_to_capture_and_replies_with_code_text(reg, tmp_path, monkeypatch):
    # Removing bot.py's site_login branch / not offering this action in Alex's DM → red
    r = route(["site_login"])
    monkeypatch.setattr(B, "TURN_RUNNER", r, raising=False)
    monkeypatch.setattr(INT, "which_source", lambda text, ctx="", **k: "zsxq")
    ex = Ex(reg)
    tag, fs, ex = run(ev(SAID), reg, FakeLlm(), ex=ex, tmp=tmp_path)
    assert tag == "site-login" and fs.replies[-1][1] == MSG
    assert ex.calls[0][0] == "login.capture" and ex.calls[0][1] == {"source": "zsxq"} and ex.calls[0][3] == "ou_alex"
    assert "site_login" in r.seen[0].prompt and r.seen[0].think == "medium"        # routing is judged by local Qwen, think level ≥ medium


def test_bot_merged_batch_keeps_request_id_of_first_message(reg, tmp_path, monkeypatch):
    # A new message in the same thread, old batch merged back and redone: request_id uses the earliest message of the batch → executor replays, no re-capture (red without merged_ids[0])
    monkeypatch.setattr(B, "TURN_RUNNER", route(["site_login"]), raising=False)
    monkeypatch.setattr(INT, "which_source", lambda text, ctx="", **k: "zsxq")
    ex = Ex(reg)
    run({**ev(SAID, mid="om_3"), "merged_ids": ["om_1", "om_2", "om_3"]}, reg, FakeLlm(), ex=ex, tmp=tmp_path)
    assert ex.calls[0][4] == LB.rid("om_1", "zsxq")


def test_router_prompt_masks_bare_token_but_keeps_message_ids(reg, tmp_path, monkeypatch):
    r = route(["dialogue"])
    monkeypatch.setattr(B, "TURN_RUNNER", r, raising=False)
    run(ev(f"登好了 {SECRET_LIKE}"), reg, FakeLlm({"content": "好"}), tmp=tmp_path)
    p = r.seen[0].prompt
    assert SECRET_LIKE not in p and "<长串已隐藏>" in p
    from feishu_bot import modelturn
    assert "om_x100b00000000000000000000000002a2" in modelturn.redact("回复 om_x100b00000000000000000000000002a2")


def test_bot_group_chat_does_not_offer_site_login(reg, tmp_path, monkeypatch):
    r = route(["site_login"])
    monkeypatch.setattr(B, "TURN_RUNNER", r, raising=False)
    ex = Ex(reg)
    tag, fs, ex = run({**ev(SAID), "chat_type": "group", "mention_ids": []}, reg, FakeLlm({"content": "好"}), ex=ex, tmp=tmp_path)
    assert ex.calls == [] and tag != "site-login"


def test_bot_other_people_cannot_trigger(reg, tmp_path, monkeypatch):
    # Sam (not Alex) says the same: not routed through owner_turn, no capture
    r = route(["site_login"])
    monkeypatch.setattr(B, "TURN_RUNNER", r, raising=False)
    from gideon.config import Principal
    import dataclasses
    reg2 = dataclasses.replace(reg, principals=reg.principals + (Principal("feishu", "ou_sam_x", "sam"),))
    ex = Ex(reg2)
    tag, fs, ex = run(ev(SAID, sender="ou_sam_x"), reg2, FakeLlm({"content": "好"}), ex=ex, tmp=tmp_path)
    assert [c for c in ex.calls if c[0] == "login.capture"] == []


def test_router_knows_the_action():
    from feishu_bot import modelturn
    assert "site_login" in modelturn.TOOLS and "登录" in modelturn.TOOLS["site_login"]
    assert modelturn.parse(AgentResult(ok=True, data={"actions": ["site_login"]})) == ("site_login",)
