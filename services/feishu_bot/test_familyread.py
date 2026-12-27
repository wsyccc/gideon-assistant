# -*- coding: utf-8 -*-
"""The whole path of grandma (read-only family member profile) in Elsa: fake Feishu / model / executor throughout."""
from __future__ import annotations

import importlib
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from feishu_bot import familyread as FR
from gideon.adapters import flowgraph as FG
from gideon.config import registry
from gideon.core.executor import Outcome
from gideon.core.store import Receipt
from gideon.gateway.llm import LLMUnavailable
from gideon.timeutil import home_tz

T = importlib.import_module("feishu_bot.test_bot")
B, F = T.B, T.F
GRANDMA = "ou_example04"
EXS_GROUP = "oc_example_family_group"
NOW = datetime(2026, 12, 24, 15, 0, tzinfo=home_tz()).timestamp()


@pytest.fixture
def reg():
    return registry()


class Ex(T.FakeEx):
    """Fake results per capability; open_ = whether there is school that day."""

    def __init__(self, reg, open_=False):
        super().__init__(reg)
        self.open = open_

    def execute(self, cid, args, *, principal_kind, principal_id, request_id=None):
        self.calls.append((cid, args, principal_kind, principal_id, request_id))
        result = {"school.day_status": {"date": args.get("date", ""), "open": self.open,
                                        "basis": [] if self.open else ["EC: Christmas Break"]},
                  "calendar.events": {"events": []},
                  "school.calendar_snapshot": {"events": [{"end": "2027-02-16"}]}}.get(cid, {"ok": True})
        rec = Receipt(request_id or "", cid, "read", args, principal_kind, principal_id, "succeeded", "", "", result=result)
        return Outcome("succeeded", cid, "ok", receipt=rec)


class Llm(T.FakeLlm):
    def chat(self, msgs, tools, **kw):
        self.tools = [t["function"]["name"] for t in tools]
        return super().chat(msgs, tools, **kw)


class Down(Llm):
    def chat(self, *a, **k):
        raise LLMUnavailable("busy")


def say(text="查一下", mid="om_g", **kw):
    return T.ev(text, mid=mid, sender=GRANDMA, **kw)


def go(reg, tmp, e, llm=None, ex=None, fs=None):
    llm, ex, fs = llm or Llm(), ex or Ex(reg), fs or T.FakeFs()
    tag = B.handle_event(e, fs=fs, reg=reg, executor=ex, llm_factory=lambda: llm, state=tmp, now=lambda: NOW)
    return tag, fs, ex, llm


def no_pending(tmp):
    return not (tmp / "pending.json").exists() or json.loads((tmp / "pending.json").read_text()) == {}


def test_school_question_answered_by_code_from_calendar(reg, tmp_path):
    # left to the model to guess / pre-query bypassing the executor (grandma as principal) -> fails
    tag, fs, ex, llm = go(reg, tmp_path, say("Mia 明天上学吗"))
    text = fs.replies[0][1]
    assert tag == "family-replied" and llm.seen == []
    assert "明天" in text and "12月25日" in text and "不上学" in text and "圣诞假" in text
    assert ("school.day_status", {"date": "2026-12-25"}, "feishu", GRANDMA, None) in ex.calls
    assert no_pending(tmp_path)


def test_school_open_answer(reg, tmp_path):
    # the code sentence hard-coded to "不上学" -> fails
    _, fs, _, _ = go(reg, tmp_path, say("Mia 明天要上学吗"), ex=Ex(reg, open_=True))
    assert "要上学" in fs.replies[0][1] and "不上学" not in fs.replies[0][1]


@pytest.mark.parametrize("text", ["帮我加个日历", "帮我记一下周五要接 Mia", "提醒我明天带水壶", "帮Mia请假",
                                  "能不能改一下钢琴课的时间?", "给老师发个消息"])
def test_write_requests_politely_refused(reg, tmp_path, text):
    # a write request reaching the model / producing a confirm card -> fails
    tag, fs, ex, llm = go(reg, tmp_path, say(text))
    assert tag == "family-refused" and fs.replies == [("om_g", FR.REFUSE)] and "这个要问 Alex" in FR.REFUSE
    assert llm.seen == [] and ex.calls == [] and no_pending(tmp_path)


@pytest.mark.parametrize("text", ["Mia 明天上学吗", "帮我看看她这周的课取消了吗", "钢琴课改到几点了?", "帮忙问一下放假到哪天",
                                  "给我发一下这周的安排", "她发烧了学校知道吗", "请问周五要带什么", "取消了没",
                                  "老师请家长带什么", "给我讲讲老师发了什么", "她可以报名什么课"])
def test_questions_are_not_writes(text):
    # criterion too broad -> fails: grandma is refused on any question
    assert not FR.wants_write(text)


def test_model_sees_only_listed_tools_and_denied_call_never_runs(reg, tmp_path):
    # agent.handle not filtering tools by persona / running off-list calls -> fails: a write is parked or executed
    llm = Llm(T.call("calendar__create_event", {"title": "x"}), {"content": "这个我帮不上。"})
    tag, fs, ex, _ = go(reg, tmp_path, say("周五去接她方便吗"), llm=llm)
    allowed = {c.replace(".", "__") for c in reg.profile("mia_readonly").capabilities}
    assert set(llm.tools) == allowed
    system = llm.seen[0][0]["content"]
    assert "简单的中文" in system and "这个要问 Alex" in system and "gmail" not in system and "backlog" not in system
    assert "calendar.create_event" not in [c[0] for c in ex.calls]
    assert tag == "family-replied" and "Alex" in fs.replies[0][1] and no_pending(tmp_path)


def test_model_claiming_it_wrote_is_replaced(reg, tmp_path):
    # exit not checking "帮您记下了" -> fails: grandma thinks it was noted
    tag, fs, _, _ = go(reg, tmp_path, say("周五钢琴课几点"), llm=Llm({"content": "好的,我帮您记下了。"}))
    assert tag == "family-refused" and fs.replies[0][1] == FR.REFUSE


def test_model_contradicting_school_calendar_is_replaced(reg, tmp_path):
    # exit not checking the school calendar -> fails: calendar says holiday but the reply says "要上学"
    _, fs, _, _ = go(reg, tmp_path, say("明天几点送她"), llm=Llm({"content": "明天要上学,8 点半送。"}))
    assert "不上学" in fs.replies[0][1] and "8 点半" not in fs.replies[0][1]


@pytest.mark.parametrize("kw,want", [
    (dict(chat_type="group", chat_id=EXS_GROUP, mention_ids=[F.ELSA_OPEN_ID]), "family-replied"),
    (dict(chat_type="group", chat_id=EXS_GROUP, mention_ids=[]), "family-ignored"),
    (dict(chat_type="group", chat_id="oc_other", mention_ids=[F.ELSA_OPEN_ID]), "family-ignored"),
])
def test_group_needs_at_in_listed_group(reg, tmp_path, kw, want):
    # group messages taken without @ / any group accepted -> fails
    tag, fs, _, _ = go(reg, tmp_path, say("Mia 明天上学吗", **kw))
    assert tag == want and bool(fs.replies) == (want == "family-replied")


def _held(tmp, key, **extra):
    pend = {key: {"ts": NOW, "src": "om_0", "items": [{"cap": "calendar.create_event", "args": {}}], "pid": "p1",
                  "actor": "alex", "rid": "r1", **extra}}
    (tmp / "pending.json").write_text(json.dumps(pend))
    return pend


def test_grandma_cannot_confirm_others_pending(reg, tmp_path):
    # read-only profile falling into the pending-confirm branch -> fails: grandma's "做" executes Alex's pending write
    pend = _held(tmp_path, "om_root")
    _, _, ex, _ = go(reg, tmp_path, say("做", chat_type="group", chat_id=EXS_GROUP, mention_ids=[F.ELSA_OPEN_ID]),
                     llm=Llm({"content": "您说的是哪件事?"}))
    assert all(c[0] != "calendar.create_event" for c in ex.calls)
    assert json.loads((tmp_path / "pending.json").read_text()) == pend


def test_grandma_card_click_does_nothing(reg, tmp_path):
    # card callback accepting the read-only profile -> fails: grandma's tap on a group card executes
    _held(tmp_path, "k", card_mid="om_card")
    ex = Ex(reg)
    act = {"sender": GRANDMA, "value": {"act": "confirm", "pid": "p1", "key": "k"}, "message_id": "om_card"}
    resp, job = B.handle_card_action(act, fs=T.FakeFs(), reg=reg, executor=ex, state=tmp_path, now=lambda: NOW)
    assert job is None and "无权限" in json.dumps(resp, ensure_ascii=False) and ex.calls == []


def test_local_model_down_falls_back_with_only_listed_reads(reg, tmp_path, monkeypatch):
    # fallback tier not excluding off-list read-only capabilities -> fails
    seen = {}

    def deep(q, ctx, reply, calls, *, reg, read_fn, exclude, accept, **kw):
        seen.update(exclude=set(exclude), ctx=ctx)
        return "老师说周五要带水壶。"
    monkeypatch.setattr(B, "DEEP_AGENT", deep)
    tag, fs, _, _ = go(reg, tmp_path, say("周五要带什么"), llm=Down())
    assert tag == "family-fallback" and "水壶" in fs.replies[0][1]
    allowed = set(reg.profile("mia_readonly").capabilities)
    assert not seen["exclude"] & allowed and {"gmail.search", "backlog.list", "web.search", "ha.presence"} <= seen["exclude"]
    assert "奶奶" in seen["ctx"]


def test_everything_down_says_so_plainly(reg, tmp_path, monkeypatch):
    # technical wording / blank when everything is down -> fails
    monkeypatch.setattr(B, "RUN_AGENT", lambda *a, **k: type("R", (), {"ok": False, "text": "", "backend": "x"})())
    tag, fs, _, _ = go(reg, tmp_path, say("老师最近说了什么"), llm=Down())
    assert tag == "family-unavailable" and fs.replies == [("om_g", FR.NOT_FOUND)]


def test_photo_is_not_taken_into_any_inbox(reg, tmp_path):
    # grandma's pictures entering the resale / mail inbox -> fails
    tag, fs, ex, llm = go(reg, tmp_path, say("", msg_type="image", images=[{"mid": "om_g", "key": "k"}]))
    assert tag == "family-nontext" and fs.replies == [("om_g", FR.NON_TEXT)] and ex.calls == [] and llm.seen == []
    assert not list(tmp_path.glob("mail*"))


def test_system_bot_does_not_know_grandma(reg, tmp_path):
    # read-only profile leaking into the system bot -> fails
    llm = Llm()
    tag = B.handle_event(say("状态", union_id="on_grandma"), fs=T.FakeFs(), reg=reg, executor=Ex(reg),
                         llm_factory=lambda: llm, state=tmp_path, bot_id="system")
    assert tag == "unauthorized" and llm.seen == []


def test_graph_edges():
    # wrong edge (still calls the model for refusals) -> fails
    app = FR.build()
    assert FG.route(app, "screen", {"route": "refuse"}) == "finish"
    assert FG.route(app, "screen", {"route": "ask"}) == "gather"
    assert FG.route(app, "gather", {"code_answer": "x"}) == "finish"
    assert FG.route(app, "gather", {}) == "local"
    assert FG.route(app, "local", {"reply": "x"}) == "finish"
    assert FG.route(app, "local", {}) == "down"


@pytest.mark.parametrize("text,narrow", [
    ("Mia 明天上学吗", True), ("明天要上学吗?", True), ("下周一学校开不开门", True), ("12月28号放假吗", True),
    ("明天孩子用去学校吗", True), ("明天要上学吗,还要带什么", False), ("明天放假去哪玩", False), ("老师说明天上学吗要带啥", False),
])
def test_code_answers_only_a_single_school_question(text, narrow):
    # fast answer on keywords alone -> fails: the second question is swallowed
    assert bool(FR.SCHOOL_ASK_RE.search(text)) is narrow


def test_second_question_goes_to_the_model(reg, tmp_path):
    # same, through the whole path
    _, _, _, llm = go(reg, tmp_path, say("明天要上学吗,还要带什么"), llm=Llm({"content": "明天放圣诞假,不用带东西。"}))
    assert llm.seen


@pytest.mark.parametrize("text,days", [("大后天上学吗", 3), ("后天上学吗", 2), ("明天上学吗", 1)])
def test_asked_day(text, days):
    # "大后天" matched as "后天" by substring -> fails
    today = datetime(2026, 12, 24).date()
    assert (FR.asked_day(text, today) - today).days == days


def test_pickup_conflict_is_said_out_loud():
    # calendar with a pickup conflict still answering flatly -> fails
    day = datetime(2026, 12, 25).date()
    line = FR.school_line({"open": False, "basis": [], "conflicts": [{"type": "x"}]}, day, day)
    assert "不上学" in line and "Alex 确认" in line


@pytest.mark.parametrize("text,bad", [
    ("明天钢琴课下午三点上课。", False), ("明天芭蕾课照常上课。", False), ("Mia 明天要上课。", True),
    ("明天要上学,别忘了。", True), ("明天学校照常上课。", True), ("明天不用上学。", False),
])
def test_course_time_is_not_a_school_claim(text, bad):
    # treating any "上课" as the school being open -> fails: a correct extracurricular answer is replaced
    assert FR.contradicts(text, {"open": False}) is bad


def test_school_evidence_is_read_through_executor(reg, tmp_path):
    # pre-query reading the cache store directly -> fails: readable even with the capability removed from the profile
    _, _, ex, _ = go(reg, tmp_path, say("周五学校要带什么"), llm=Llm({"content": "老师说带水壶。"}))
    assert any(c[0] == "school.cache_search" and c[3] == GRANDMA for c in ex.calls)


def test_reply_rewritten_by_outlet_is_checked_again(reg, tmp_path, monkeypatch):
    # no re-check after the exit rewrite -> fails: "帮您记下了" in the rewrite goes straight to grandma
    monkeypatch.setattr(B, "family_text", lambda *a, **k: "好的,我帮您记下了。")
    tag, fs, _, _ = go(reg, tmp_path, say("周五钢琴课几点"), llm=Llm({"content": "周五四点。"}))
    assert tag == "family-refused" and fs.replies == [("om_g", FR.REFUSE)]


def test_grandma_turns_stay_out_of_mistakebook(reg, tmp_path, monkeypatch):
    # mistake book sampling as usual -> fails: grandma's topic and lookups are stored
    from gideon.agents import mistakebook as MB
    kept = []
    monkeypatch.setattr(MB, "enabled", lambda: True)
    for name in ("safe_record", "maybe_sample_positive"):
        monkeypatch.setattr(MB, name, lambda **k: kept.append(k))
    go(reg, tmp_path, say("周五钢琴课几点"), llm=Llm({"content": "周五四点。"}))
    assert kept == []


class OneRead(Llm):
    """The local model dies after one successful lookup."""

    def chat(self, msgs, tools, **kw):
        if not any(m.get("role") == "tool" for m in msgs):
            return T.call("school__exs_search", {"query": "bottle"})
        raise LLMUnavailable("busy")


def test_plain_fallback_keeps_what_was_read_and_cannot_search(reg, tmp_path, monkeypatch):
    # text-only fallback dropping what was found / letting the search-enabled backend take it -> fails
    tasks = []

    def run_agent(task, **kw):
        tasks.append(task)
        return type("R", (), {"ok": True, "text": "老师让带水壶。", "backend": "codex"})()

    class Found(Ex):
        def execute(self, cid, args, **kw):
            out = super().execute(cid, args, **kw)
            if cid == "school.exs_search":
                out.receipt.result = {"items": [{"title": "Bring a water bottle"}]}
            return out

    monkeypatch.setattr(B, "DEEP_AGENT", lambda *a, **k: None)
    monkeypatch.setattr(B, "RUN_AGENT", run_agent)
    tag, fs, _, _ = go(reg, tmp_path, say("周五带啥"), llm=OneRead(), ex=Found(reg))
    assert tag == "family-fallback" and "水壶" in fs.replies[0][1]
    assert "water bottle" in tasks[0].prompt and tasks[0].no_search


def test_cloud_agent_run_is_asked_without_web_search(reg):
    # escalate not passing no_search -> fails: questions about the child's schedule go to a backend whose search can't be turned off
    from feishu_bot import deepanswer as DA
    seen = []

    def run(task, **kw):
        seen.append(task)
        return type("R", (), {"ok": False})()

    DA.escalate("带啥", "", "", [], reg=reg, run=run, no_search=True)
    assert seen and seen[0].no_search


def test_exit_rewrite_never_calls_a_model(monkeypatch):
    # exit rewrite going through runner (including the backend with search always on) -> fails
    from gideon import plainout
    monkeypatch.setattr(plainout, "enabled", lambda: True)
    monkeypatch.setattr(plainout, "default_rewrite", lambda: pytest.fail("叫了模型改写"))
    assert "水壶" in B.family_text("## 结论\n发生了什么:老师说带水壶\n细节:`school_cache.py` 里写的")


def test_week_after_next_is_not_next_week():
    # "下下周一" read as next Monday -> fails: off by a week
    today = datetime(2026, 12, 24).date()      # Thursday
    assert FR.asked_day("下下周一上学吗", today).isoformat() == "2027-01-04"
    assert FR.asked_day("下周一上学吗", today).isoformat() == "2026-12-28"
    assert FR.asked_day("下下个月上学吗", today) is None


def test_other_days_in_the_reply_are_not_judged_by_todays_calendar():
    # checking a one-day status against the whole reply -> fails: a correct "下周一要上学" replaces everything
    today = datetime(2026, 12, 24).date()
    day = datetime(2026, 12, 25).date()
    st = {"open": False}
    assert not FR.contradicts("明天不上学。下周一要上学。", st, day, today)
    assert not FR.contradicts("明天放假。假期结束后照常上学。", st, day, today)
    assert FR.contradicts("明天要上学。", st, day, today)


def test_unknown_campus_marker_is_not_called_school_day(reg, tmp_path):
    # unrecognised marker concluding by the default open=true -> fails
    class Marker(Ex):
        def execute(self, cid, args, **kw):
            out = super().execute(cid, args, **kw)
            if cid == "school.day_status":
                out.receipt.result = {"open": True, "basis": [], "events": [{"summary": "WC: No School"}]}
            return out

    _, fs, _, llm = go(reg, tmp_path, say("Mia 明天上学吗"), ex=Marker(reg))
    text = fs.replies[0][1]
    assert "看不准" in text and "要上学" not in text and "校历上写的)" not in text and llm.seen == []


def test_claim_without_any_lookup_is_not_sent(reg, tmp_path, monkeypatch):
    # model reporting times / teacher notices with no lookup, and it's sent -> fails
    monkeypatch.setattr(B, "DEEP_AGENT", lambda *a, **k: None)
    monkeypatch.setattr(B, "RUN_AGENT", lambda *a, **k: pytest.fail("没有凭据还叫无工具云端"))
    tag, fs, _, _ = go(reg, tmp_path, say("她几点下课"), llm=Llm({"content": "老师说下午 3 点下课。"}))
    assert tag == "family-unavailable" and fs.replies == [("om_g", FR.NOT_FOUND)]


@pytest.mark.parametrize("text,claim", [
    ("我已经取消了明天的接送", True), ("好的,我把接送删掉了。", True), ("学校已经取消了周五的课。", False), ("老师给家长发了通知。", False),
])
def test_first_person_done_claims(text, claim):
    # "我已经取消了…" slipping through -> fails: the family thinks the pickup is cancelled
    assert bool(FR.DONE_CLAIM_RE.search(text)) is claim


@pytest.mark.parametrize("text", ["帮我看看 Alex 最近的邮件", "号池还剩多少额度", "最近有什么撸毛的好货", "Alex 在不在家"])
def test_off_topic_is_sent_to_alex_without_a_model(reg, tmp_path, text):
    # seen live: a mail question ran minutes and answered "not found, ask later" -> fails
    tag, fs, ex, llm = go(reg, tmp_path, say(text))
    assert tag == "family-refused" and fs.replies == [("om_g", FR.OFF_TOPIC)] and "这个要问 Alex" in FR.OFF_TOPIC
    assert llm.seen == [] and ex.calls == []


def test_denied_tool_then_nothing_found_says_ask_alex(reg, tmp_path, monkeypatch):
    # the model asked for off-list things and answered "没查到" -> fails: grandma keeps asking
    class Wants(Llm):
        def chat(self, msgs, tools, **kw):
            if not any(m.get("role") == "tool" for m in msgs):
                return T.call("backlog__list", {})
            raise LLMUnavailable("忙")

    monkeypatch.setattr(B, "DEEP_AGENT", lambda *a, **k: None)
    tag, fs, _, _ = go(reg, tmp_path, say("家里还有啥活没干完"), llm=Wants())
    assert tag == "family-refused" and fs.replies == [("om_g", FR.OFF_TOPIC)]


def test_unpublished_date_is_not_called_a_school_day(reg, tmp_path):
    # school calendar not published that far yet still says "要上学" by default open=true -> fails
    _, fs, _, llm = go(reg, tmp_path, say("4月20号上学吗"), ex=Ex(reg, open_=True))
    text = fs.replies[0][1]
    assert "还没发布" in text and "要上学" not in text and llm.seen == []


@pytest.mark.parametrize("text", ["帮我确认钢琴课取消了吗", "能不能帮我核对一下改了没", "帮我订的课取消了吗"])
def test_status_questions_are_not_cancel_orders(text):
    # "取消了吗" taken as a cancel command -> fails
    assert not FR.wants_write(text)


@pytest.mark.parametrize("result,found", [
    ({"results": []}, False), ({"events": []}, False), ({"found": False}, False),
    ({"results": [{"title": "x"}]}, True), ({"open": True}, True),
])
def test_empty_reads_are_not_evidence(result, found):
    # an empty list counted as evidence -> fails: times reported with no notice found
    assert FR.looked({}, [{"status": "succeeded", "result": {"receipt": {"result": result}}}]) is found


def test_cloud_guess_without_evidence_is_not_accepted(reg, tmp_path, monkeypatch):
    # acceptance ignoring sure -> fails: with every source empty the model's guess goes to grandma
    from feishu_bot import deepanswer as DA
    seen = {}

    def deep(q, ctx, reply, calls, *, accept, **kw):
        seen["guess"] = accept("大概三点下课。", DA.Deep("大概三点下课。", sure=False))
        seen["sure"] = accept("老师说带水壶。", DA.Deep("老师说带水壶。", sure=True))
        return None

    monkeypatch.setattr(B, "DEEP_AGENT", deep)
    go(reg, tmp_path, say("周五要带什么"), llm=Down())
    assert seen == {"guess": False, "sure": True}


def test_local_model_is_called_without_the_full_catalog(reg, tmp_path):
    # production model client still injecting the full capability catalogue -> fails: off-profile capabilities and stored credential names in grandma's prompt
    seen = []

    class Spy(Llm):
        def chat(self, msgs, tools, **kw):
            seen.append(kw.get("catalog"))
            return super().chat(msgs, tools, **kw)

    go(reg, tmp_path, say("周五钢琴课几点"), llm=Spy({"content": "周五四点。"}))
    assert seen and set(seen) == {False}


# ------------------------------------------------------------------ small talk / general knowledge goes to the model

@pytest.mark.parametrize("text,answer", [("红烧肉怎么做才不腻", "先把肉焯水,小火炖一个小时就不腻了。"),
                                         ("立春是什么意思", "立春是二十四节气的头一个,表示春天开始了。")])
def test_general_knowledge_is_answered(reg, tmp_path, text, answer):
    # general knowledge answered with "这个要问 Alex" / "没查到" again -> fails
    llm = Llm({"content": answer})
    tag, fs, _, _ = go(reg, tmp_path, say(text), llm=llm)
    assert tag == "family-replied" and answer[:8] in fs.replies[0][1]
    assert "闲聊和一般知识" in llm.seen[0][0]["content"]


def test_general_question_falls_back_to_toolless_cloud(reg, tmp_path, monkeypatch):
    # local model down and a general question not sent to the tool-less cloud because "nothing was found" -> fails
    monkeypatch.setattr(B, "DEEP_AGENT", lambda *a, **k: None)
    monkeypatch.setattr(FR.fallback, "cloud_answer", lambda *a, **k: "焯水以后小火慢炖就行。")
    tag, fs, _, _ = go(reg, tmp_path, say("红烧肉怎么做才不腻"), llm=Down())
    assert tag == "family-fallback" and "小火慢炖" in fs.replies[0][1]


def test_general_question_does_not_let_family_schedule_through(reg, tmp_path, monkeypatch):
    # unchecked family schedule let through under the general-question door -> fails
    monkeypatch.setattr(B, "DEEP_AGENT", lambda *a, **k: None)
    monkeypatch.setattr(FR.fallback, "cloud_answer", lambda *a, **k: "老师说 3 点放学。")
    tag, fs, _, _ = go(reg, tmp_path, say("给我讲个笑话"), llm=Llm({"content": "Mia 下午 3 点放学。"}))
    assert tag == "family-unavailable" and fs.replies == [("om_g", FR.NOT_FOUND)]


@pytest.mark.parametrize("out,want", [({"message_id": "om_r"}, ["答"]), ({"message_id": "om_r", "sent_text": "改过的答"}, ["改过的答"]), (None, []),
                                      ({"sent_text": "没拿到消息号"}, []), ({"message_id": "om_r", "readback": ["ok", "missing"]}, [])])
def test_only_a_delivered_reply_is_recorded(reg, out, want):
    # a reply superseded and never sent recorded as "answered", corrections take it as the wrong answer she saw -> fails
    got = []
    t = SimpleNamespace(superseded=lambda: False, say=lambda *a, **k: out, record=lambda text, calls: got.append(text))
    FR.finish({"turn": t, "reply": "答", "fixed": True, "tag": "family-replied", "calls": []})
    assert got == want


def test_short_follow_up_about_class_time_still_needs_a_source(reg, tmp_path, monkeypatch):
    # topic is the piano lesson, follow-up "那什么时候?" and the local model states a time -> fails
    monkeypatch.setattr(B, "DEEP_AGENT", lambda *a, **k: None)
    monkeypatch.setattr(FR.fallback, "cloud_answer", lambda *a, **k: "下午 4 点。")
    fs = T.FakeFs(thread=[{"id": "om_1", "from_bot": False, "text": "Mia 周五钢琴课", "sender": GRANDMA},
                          {"id": "om_g", "from_bot": False, "text": "那什么时候?", "sender": GRANDMA}])
    e = say("那什么时候?", thread_id="omt_1", root_id="om_1")
    tag, fs, _, _ = go(reg, tmp_path, e, llm=Llm({"content": "下午 4 点。"}), fs=fs)
    assert tag == "family-unavailable" and fs.replies == [("om_g", FR.NOT_FOUND)]


@pytest.mark.parametrize("text", ["Alex 在家吗", "爸爸几点回来", "Sam 去哪了", "家里还有多少存款"])
def test_private_questions_still_go_to_alex(reg, tmp_path, text):
    # opening general knowledge also opens privacy such as who is home / money -> fails
    tag, fs, ex, llm = go(reg, tmp_path, say(text))
    assert tag == "family-refused" and llm.seen == [] and ex.calls == []


@pytest.mark.parametrize("text", ["mia 何时出门", "几点出发", "宝宝回家了吗"])
def test_schedule_questions_count_as_family_data(text):
    assert FR.family_data(text)
