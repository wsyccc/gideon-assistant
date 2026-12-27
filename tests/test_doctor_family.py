# -*- coding: utf-8 -*-
"""doctor extended to Sam / grandma: the asker only gets the corrected answer; what went wrong, the root cause and the item id go to Alex only, via the system bot.
All with fake Feishu / model / executor / sender; identities and read-only profiles come from the real config/actors.toml.
Chat messages, model outputs and card texts below are Chinese by design."""
from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest

from gideon import config as C
from gideon import notifycat
from gideon import ownerdm
from gideon.agents.base import AgentResult, Attempt
from gideon.coord import ops as CO
from gideon.doctor import family as FM
from gideon.doctor import hook as H
from gideon.doctor import run as R
from gideon.doctor import store as S
from gideon.doctor import trigger as T
from tests.test_doctor import NOW, FakeBL, FakeFs

REG = C.registry()
IDS = {"sam": "ou_example02", "grandma": "ou_example04"}
WRONG = "下周一放假,不上学。"
FIXED = "下周一要上学,学校校历上是正常上课的一天。"
ASKED = "Mia 下周一上学吗"
UNHAPPY = "你又错了,根本不对"
CARD = SimpleNamespace(id="school-day", title="上学日", expert="gideon-calendar")
DIAG = {"answer": "", "reply_ok": False, "cause": "wrong_data", "analysis": "把圣诞假的区间多算了一天,下周一已经开学",
        "evidence": [WRONG], "severity": "P1", "title": "上学日回答把假期多算一天", "fix": "全天事件的结束日不含当天",
        "card": "school-day", "existing": "", "reads": []}
FORBIDDEN = re.compile(r"纠错|复核|doctor|根因|排期|bl-[0-9a-f]{8}|dc-[0-9a-f]{8}")


def thread(who):
    u = IDS[who]
    return [{"id": "om_q", "from_bot": False, "text": ASKED, "sender": u},
            {"id": "om_a", "from_bot": True, "text": WRONG},
            {"id": "om_u", "from_bot": False, "text": UNHAPPY, "sender": u},
            {"id": "om_after", "from_bot": True, "text": "好的,我再看看。"}]


def mk(who, chat="p2p", mid="om_u", level=T.STRONG, ts=NOW - 120):
    return S.new_case(kind="unhappy", mid=mid, thread="omt_" + who, thread_id="omt_" + who, root_id="", text=UNHAPPY, bot="elsa",
                      pkind="feishu", sender=IDS[who], actor=who, level=level, rule="deny", hit="", chat_type=chat, now=ts)


class Model:
    """Result by task name: doctor-answer = answer for the asker, doctor = root cause."""

    def __init__(self, answers=({"answer": FIXED, "reads": []},), diag=(DIAG,), judge=None):
        self.q = {"doctor-answer": list(answers), "doctor": list(diag), "doctor-judge": [judge] if judge else []}
        self.tasks = []

    def __call__(self, task, chain=R.CHAIN):
        self.tasks.append(task)
        o = self.q[task.name].pop(0) if self.q[task.name] else None
        if o is None:
            return AgentResult(ok=False, attempts=[Attempt(chain[0], "unavailable", "x")])
        return AgentResult(ok=True, backend=chain[0], text=json.dumps(o, ensure_ascii=False), data=o)

    def prompts(self, name):
        return [t.prompt for t in self.tasks if t.name == name]


class Tell:
    def __init__(self, *results):
        self.sent, self.results = [], list(results)

    def __call__(self, title, body, rid):
        self.sent.append((title, body, rid))
        return self.results.pop(0) if self.results else "succeeded"


PUBLISHED = {"events": [{"start": "2099-06-01", "end": "2099-06-02", "summary": "Last day"}]}


def school_open(cap, params, pkind, sender):
    if cap == "school.calendar_snapshot":
        return PUBLISHED
    return {"date": params.get("date", ""), "open": True}


def deps(fs, run, tell, bl=None, read=school_open, real=True):
    return R.Deps(fs_for=lambda b: fs, reg=REG, bl=bl if bl is not None else FakeBL(), run_agent=run, read=read, cards=[CARD],
                  real=real, now=lambda: NOW, tell=tell)


@pytest.fixture(autouse=True)
def queued(monkeypatch):
    got = []
    monkeypatch.setattr(CO, "queue_add", lambda bl, ids, after="": got.append((tuple(ids), after)) or CO.Enqueued(list(ids), {}))
    return got


# ------------------------------------------------------------------ acceptance replay: asker gets only the answer, Alex the details

@pytest.mark.parametrize("who,name", [("sam", "Sam"), ("grandma", "奶奶")])
def test_family_gets_only_the_fixed_answer_and_alex_gets_the_card(who, name, queued):
    # Red if: the asker receives the header / item id / root cause, or Alex gets no card (who asked / question / wrong answer / correction / root cause / item), any one missing
    case, fs, bl, tell, model = mk(who), FakeFs(thread(who)), FakeBL(), Tell(), Model()
    assert R.process(case, deps(fs, model, tell, bl=bl)) == "filed"
    [(mid, said, _)] = fs.sent
    assert mid == "om_u" and said == FIXED and not FORBIDDEN.search(said)
    [(title, body, _)] = tell.sent
    [bid] = bl.byid
    assert title.startswith(name)
    for part in (f"**谁问的**:{name}(Elsa 单聊)", ASKED, WRONG, f"已发给{name}", FIXED, "数据不对", bid, "上学日回答把假期多算一天"):
        assert part in body, part
    got = S.get(case["id"])
    assert got["status"] == "filed" and got["pending_tell"] is None and got["told"] == "succeeded"
    assert f"Asker: {who}" in bl.byid[bid].notes and f"{name} said:" in bl.byid[bid].notes
    assert queued == [((bid,), "")]


def test_answer_model_sees_nothing_the_asker_cannot():
    # Red if: items / feature cards leak into the prompt that answers the asker → may be passed to grandma verbatim
    bl = FakeBL([SimpleNamespace(id="bl-0000beef", title="resale floor price leak", status="open", priority="P0", expert="gideon-dev", log=[])])
    model = Model()
    R.process(mk("grandma"), deps(FakeFs(thread("grandma")), model, Tell(), bl=bl))
    [p] = model.prompts("doctor-answer")
    assert "resale floor" not in p and "bl-0000beef" not in p and "school-day" not in p and ASKED in p
    assert "[奶奶]" in p and "[Alex]" not in p
    diag = model.prompts("doctor")[0]
    assert "这次提问、不满的是奶奶" in diag and "[奶奶]" in diag


def test_grandma_reads_stay_inside_profile_and_answer_is_offline():
    # Red if: her case can read capabilities outside the list (home machines / presence), or that step has web access
    calls = []

    def read(cap, params, pkind, sender):
        calls.append((cap, sender))
        return {"date": "2027-01-04", "open": True}
    reads = {"answer": "", "reads": [{"cap": "ha.presence", "args": {}}, {"cap": "school.calendar_snapshot", "args": {}}]}
    model = Model(answers=(reads, {"answer": FIXED, "reads": []}))
    R.process(mk("grandma"), deps(FakeFs(thread("grandma")), model, Tell(), read=read))
    assert {c for c, _ in calls} == {"school.day_status", "school.calendar_snapshot"}      # the one outside the list is not read
    assert all(s == IDS["grandma"] for _, s in calls)          # read as her; the executor enforces the profile again
    first = model.tasks[0]
    assert first.web is False and "ha.presence" not in first.prompt
    assert "ha.presence:不能代查" in model.prompts("doctor-answer")[1]
    assert set(FM.read_caps(REG, mk("grandma"))) <= set(REG.profile("mia_readonly").capabilities)


def test_sam_reads_in_group_are_school_only():
    # Red if: in a group thread it reads presence / home machines for Sam and everyone sees the result
    assert set(FM.read_caps(REG, mk("sam", chat="group", mid="om_g"))) <= set(FM.GROUP_SAFE)
    assert "ha.presence" in FM.read_caps(REG, mk("sam"))


@pytest.mark.parametrize("bad", ["刚才纠错了一下:下周一要上学。", "已排期 bl-12345678 去修,下周一要上学。",
                                 "我已经帮您记下了,下周一要上学。", "请把通知发给我,我再看。"])
def test_bad_answer_is_fed_back_not_sent(bad):
    # Red if: an answer with correction wording / item id / claiming to have changed something / asking the asker for material is sent
    model = Model(answers=({"answer": bad, "reads": []}, {"answer": FIXED, "reads": []}))
    fs = FakeFs(thread("sam"))
    R.process(mk("sam"), deps(fs, model, Tell()))
    assert [t for _, t, _ in fs.sent] == [FIXED]
    assert "上一版不合格" in model.prompts("doctor-answer")[1]


def test_answer_against_school_calendar_is_not_sent():
    # Red if: the corrected answer contradicts the school calendar read by code
    fs = FakeFs([{**thread("sam")[0], "text": "Mia 明天上学吗"}, *thread("sam")[1:]])
    model = Model(answers=({"answer": "明天不用上学,放假。", "reads": []}, {"answer": "明天要上学。", "reads": []}))
    R.process(mk("sam"), deps(fs, model, Tell()))
    assert [t for _, t, _ in fs.sent] == ["明天要上学。"]


def test_family_time_claim_without_any_lookup_is_not_sent():
    # Red if: a class time is given with nothing looked up
    fs = FakeFs([{**thread("grandma")[0], "text": "Mia 钢琴课几点"}, *thread("grandma")[1:]])
    model = Model(answers=({"answer": "钢琴课下午4点上课。", "reads": []}, {"answer": "奶奶,这个我这会儿没查到。", "reads": []}))
    R.process(mk("grandma"), deps(fs, model, Tell()))
    assert [t for _, t, _ in fs.sent] == ["奶奶,这个我这会儿没查到。"]


def answered(who):
    """Elsa already answered correctly after the complaint."""
    return [dict(m, text=FIXED) if m["id"] == "om_after" else m for m in thread(who)]


def test_already_right_sends_nothing_to_asker_but_tells_alex():
    # Red if: Elsa already answered correctly later and it is sent again
    tell, fs = Tell(), FakeFs(answered("sam"))
    model = Model(answers=({"answer": FIXED, "already_correct": True, "reads": []},))
    assert R.process(mk("sam"), deps(fs, model, tell)) == "filed"
    assert fs.sent == [] and "已经答对了" in tell.sent[0][1]


@pytest.mark.parametrize("quoted", ["", "好的,我再看看。", "这句话机器人没说过,是模型编的"])
def test_already_right_needs_a_real_quote_from_the_later_reply(quoted):
    # Red if: "let me check again" / a made-up quote counts as already correct → the asker never gets the correction
    fs = FakeFs(thread("sam"))
    model = Model(answers=({"answer": quoted, "already_correct": True, "reads": []}, {"answer": FIXED, "reads": []}))
    R.process(mk("sam"), deps(fs, model, Tell()))
    assert [t for _, t, _ in fs.sent] == [FIXED]


def test_dry_run_sends_nothing_even_with_leftover_answer_or_card():
    # Red if: a dry run meets an unsent answer / detail card and really sends it
    fs, tell = FakeFs(thread("sam")), Tell()
    ready = S.update(mk("sam")["id"], fix={"state": "ready", "text": FIXED})
    assert R.process(ready, deps(fs, Model(), tell, real=False)) == "dry-run"
    pending = S.update(mk("grandma", mid="om_p")["id"], status="retry", pending_tell={"status": "capped", "log": "x"})
    assert R.process(pending, deps(fs, Model(), tell, real=False)) == "dry-run"
    assert fs.sent == [] and tell.sent == []


def test_group_reads_drop_family_calendar_titles():
    # Red if: reading the school calendar in a group thread brings family-calendar pickup titles to the model → leaks to the group
    def read(cap, params, pkind, sender):
        if cap == "school.calendar_snapshot":
            return {**PUBLISHED, "fallback": "Sam 出差"}
        return {"date": params.get("date"), "open": True, "conflicts": ["Sam 出差周,Alex 接"], "fallback": "x"}
    reads = {"answer": "", "reads": [{"cap": "school.day_status", "args": {"date": "2027-01-04"}},
                                     {"cap": "school.calendar_snapshot", "args": {}}]}
    model = Model(answers=(reads, {"answer": FIXED, "reads": []}))
    R.process(mk("sam", chat="group", mid="om_u"), deps(FakeFs(thread("sam")), model, Tell(), read=read))
    assert all("出差" not in p for p in model.prompts("doctor-answer"))


def test_turn_record_of_someone_else_or_outside_scope_is_dropped():
    # Red if: another person's receipts / capability results the asker may not read get into the answer prompt
    secret = {"cap": "ha.presence", "status": "succeeded", "result": "Alex 在公司"}
    case = mk("grandma")
    assert FM.visible_turn(REG, case, {"actor": "alex", "calls": [secret]}) == {}
    assert FM.visible_turn(REG, case, {"actor": "grandma", "calls": [secret]})["calls"] == []
    group = mk("sam", chat="group", mid="om_g")
    ok = {"cap": "school.day_status", "status": "succeeded", "result": {"conflicts": ["x"]}}
    assert FM.visible_turn(REG, group, {"actor": "sam", "calls": [ok]})["calls"] == [
        {"cap": "school.day_status", "status": "succeeded"}]


@pytest.mark.parametrize("asked", ["Alex 在家吗", "帮我记下周三接她"])
def test_grandma_private_or_write_question_never_gets_a_new_answer(asked):
    # Red if: a question the read-only profile refuses gets answered during correction
    msgs = [dict(m, text=asked) if m["id"] == "om_q" else m for m in thread("grandma")]
    fs, model, tell = FakeFs(msgs), Model(), Tell()
    assert R.process(mk("grandma"), deps(fs, model, tell)) == "filed"
    assert fs.sent == [] and model.prompts("doctor-answer") == [] and "什么都没收到" in tell.sent[0][1]


def test_grandma_answer_with_adult_private_content_is_not_sent():
    fs = FakeFs(thread("grandma"))
    model = Model(answers=({"answer": "Alex 在公司,下周一要上学。", "reads": []}, {"answer": FIXED, "reads": []}))
    R.process(mk("grandma"), deps(fs, model, Tell()))
    assert [t for _, t, _ in fs.sent] == [FIXED]


def test_ticket_number_glued_to_chinese_is_caught():
    assert FM.FORBIDDEN_RE.search("记在bl-12345678里了") and FM.FORBIDDEN_RE.search("见dc-0a1b2c3d。")


def test_reply_target_wins_over_latest_bot_message():
    # Red if: the reply target is the first answer but the last one is taken as the complained-about one
    msgs = thread("sam")
    msgs.insert(2, {"id": "om_a2", "from_bot": True, "text": "另外钢琴课照常。"})
    tell = Tell()
    case = S.update(mk("sam")["id"], aimed="om_a")
    R.process(case, deps(FakeFs(msgs), Model(), tell))
    wrong = tell.sent[0][1].split("**错的回答**")[1].split("**")[0]
    assert WRONG in wrong and "钢琴课" not in wrong


def test_deduped_push_of_unknown_result_is_not_called_delivered(monkeypatch):
    # Red if: the same request_id hits an old push with unknown outcome and counts as delivered → Alex may never have got it
    from gideon import notifyclient

    def push(title, body, category, request_id="", result=None):
        result.update(deduped=True, dedup_status="unknown")
        return "succeeded"
    monkeypatch.setattr(notifyclient, "push", push)
    assert R.default_deps(real=True).tell("t", "b", "r1") == "unknown"


def test_no_answer_after_retries_asker_gets_nothing_alex_is_told():
    # Red if: the cloud yields no corrected answer and the asker hears anything, or Alex doesn't know
    case, fs, tell = mk("grandma"), FakeFs(thread("grandma")), Tell()
    states = [R.process(S.get(case["id"]), deps(fs, Model(answers=()), tell)) for _ in range(R.MAX_TRIES)]
    assert states == ["retry"] * (R.MAX_TRIES - 1) + ["filed"]
    assert fs.sent == [] and "奶奶那边什么都没收到" in tell.sent[0][1]


def test_diagnosis_failure_after_answer_still_tells_alex_once_and_never_resends():
    # Red if: root cause fails three times → case failed; a rerun ⛔ resends to the asker, Alex must get the card
    case, fs, tell = mk("sam"), FakeFs(thread("sam")), Tell()
    states = [R.process(S.get(case["id"]), deps(fs, Model(diag=()), tell)) for _ in range(R.MAX_TRIES)]
    assert states == ["retry", "retry", "failed"]
    assert [t for _, t, _ in fs.sent] == [FIXED] and len(tell.sent) == 1
    assert "没分析出来" in tell.sent[0][1] and "没走完" in tell.sent[0][1]


def test_tell_failure_is_retried_with_new_request_id_and_unknown_is_not():
    # Red if: a detail card certainly not sent counts as sent (Alex never knows) / an unknown outcome is resent
    case, fs, tell, model = mk("sam"), FakeFs(thread("sam")), Tell("failed", "succeeded"), Model()
    assert R.process(case, deps(fs, model, tell)) == "retry"
    assert R.process(S.get(case["id"]), deps(fs, model, tell)) == "filed"
    assert [r.rsplit(":", 1)[1] for _, _, r in tell.sent] == ["0", "1"]
    assert len(fs.sent) == 1 and len(model.prompts("doctor")) == 1
    case2, tell2 = mk("grandma"), Tell("unknown")
    assert R.process(case2, deps(FakeFs(thread("grandma")), Model(), tell2)) == "filed"
    assert len(tell2.sent) == 1


def test_crash_while_sending_never_resends():
    # Red if: the process dies while sending to the asker (case says sending) → the next round sends again
    case, fs, tell = mk("sam"), FakeFs(thread("sam")), Tell()
    S.update(case["id"], fix={"state": "sending", "text": FIXED}, ctx={"question": ASKED, "wrong": WRONG})
    R.process(S.get(case["id"]), deps(fs, Model(), tell))
    assert fs.sent == [] and "结果不明" in tell.sent[0][1]


def test_ready_answer_left_over_is_sent_on_next_tick():
    # Red if: it died with the answer ready but unsent → the next round skips to root cause and the asker never gets it
    case, fs, model = mk("sam"), FakeFs(thread("sam")), Model()
    S.update(case["id"], fix={"state": "ready", "text": FIXED})
    R.process(S.get(case["id"]), deps(fs, model, Tell()))
    assert [t for _, t, _ in fs.sent] == [FIXED] and model.prompts("doctor-answer") == []


def test_send_readback_mismatch_is_unknown_and_alex_told():
    fs, tell = FakeFs(thread("sam")), Tell()
    fs.readback = "别的内容"
    assert R.process(mk("sam"), deps(fs, Model(), tell)) == "filed"
    assert len(fs.sent) == 1 and "结果不明" in tell.sent[0][1]


def test_dry_run_sends_nothing():
    fs, tell, bl = FakeFs(thread("sam")), Tell(), FakeBL()
    case = mk("sam")
    d = deps(fs, Model(), tell, bl=bl, real=False)
    assert R.process(case, d) == "dry-run"
    assert fs.sent == [] and tell.sent == [] and not bl.byid and FIXED in "\n".join(d.out)
    assert S.get(case["id"])["status"] == "new"


def test_tick_exception_on_family_case_still_reaches_alex(monkeypatch):
    # Red if: exceptions use up the tries → case failed but nobody tells Alex
    case, tell = mk("sam"), Tell()

    def boom(*a, **k):
        raise KeyError("x")
    monkeypatch.setattr(FM, "correct", boom)
    for _ in range(R.MAX_TRIES + 1):
        R.tick(deps(FakeFs(thread("sam")), Model(), tell), only=case["id"])
    assert S.get(case["id"])["status"] == "failed" and len(tell.sent) == 1


def test_capped_family_case_tells_alex(monkeypatch):
    monkeypatch.setattr(R, "MAX_PER_DAY", 0)
    tell = Tell()
    assert R.process(mk("grandma"), deps(FakeFs(thread("grandma")), Model(), tell)) == "capped"
    assert "名额用完" in tell.sent[0][1] and ASKED in tell.sent[0][1]


def test_weak_complaint_judged_with_the_askers_name():
    model = Model(judge={"unhappy": False, "why": "只是问问"})
    assert R.process(mk("grandma", level=T.WEAK), deps(FakeFs(thread("grandma")), model, Tell())) == "not_unhappy"
    assert "奶奶(家里人)" in model.prompts("doctor-judge")[0]


def test_mistakebook_sample_tagged_with_actor(monkeypatch):
    # Red if: family samples are not recorded and tagged with actor
    from gideon.agents import mistakebook as MB
    kept = []
    monkeypatch.setattr(MB, "safe_record", lambda **k: kept.append(k))
    R.process(mk("grandma"), deps(FakeFs(thread("grandma")), Model(), Tell()))
    [row] = kept
    assert row["meta"]["actor"] == "grandma" and row["qwen_output"] == WRONG and row["final_answer"] == FIXED


# ------------------------------------------------------------------ hook and card category

def test_hook_takes_family_but_not_others():
    # Red if: Sam / grandma file no case, or others (Mia / unknown) do; "said it again" compares only with one's own previous message
    kw = dict(thread="omt_h", bot="elsa", pkind="feishu", sender="ou_x", thread_id="omt_h", chat_type="p2p", now=NOW)
    assert H.observe(mid="om_1", text=UNHAPPY, actor="sam", **kw)["actor"] == "sam"
    assert H.observe(mid="om_2", text=UNHAPPY, actor="grandma", **kw)["rule"] == "deny"
    assert H.observe(mid="om_3", text=UNHAPPY, actor="mia", **kw) is None
    assert H.observe(mid="om_4", text=ASKED, actor="sam", **kw) is None
    assert H.observe(mid="om_5", text=ASKED, actor="grandma", **kw) is None       # someone else asking the same ⛔ counts as them repeating it


def test_replay_accepts_family_message():
    fs = FakeFs(thread("grandma"))
    fs.get_message_raw = lambda mid: {"chat_id": "oc_x"}
    fs.chat_mode = lambda cid: "p2p"
    case, why = H.replay(fs, REG.principals, mid="om_u", thread_id="omt_rp", now=NOW)
    assert case["actor"] == "grandma" and case["sender"] == IDS["grandma"], why


def test_replay_refuses_family_message_in_group():
    # Red if: a group message without @Elsa / in an unregistered group gets replayed and posted to the group
    fs = FakeFs(thread("grandma"))
    fs.get_message_raw = lambda mid: {"chat_id": "oc_x"}
    fs.chat_mode = lambda cid: "group"
    case, why = H.replay(fs, REG.principals, mid="om_u", thread_id="omt_rp", now=NOW)
    assert case is None and "1:1" in why


def test_unpublished_calendar_is_not_a_basis():
    # Red if: the calendar isn't published for that day, open=true is only the default, yet sent as a conclusion
    def read(cap, params, pkind, sender):
        return {"events": []} if cap == "school.calendar_snapshot" else {"date": params.get("date"), "open": True}
    fs = FakeFs(thread("grandma"))
    model = Model(answers=({"answer": FIXED, "reads": []}, {"answer": "奶奶,这个我这会儿没查到。", "reads": []}))
    R.process(mk("grandma"), deps(fs, model, Tell(), read=read))
    assert [t for _, t, _ in fs.sent] == ["奶奶,这个我这会儿没查到。"]


def test_relative_day_is_counted_from_when_they_asked():
    # Red if: the case runs two days later and 「明天」 is counted from the run day
    days = []

    def read(cap, params, pkind, sender):
        days.append(params.get("date"))
        return school_open(cap, params, pkind, sender)
    msgs = [dict(m, text="Mia 明天上学吗") if m["id"] == "om_q" else m for m in thread("sam")]
    asked = NOW - 2 * 86400
    R.process(mk("sam", ts=asked), deps(FakeFs(msgs), Model(), Tell(), read=read))
    want = R.datetime.fromtimestamp(asked + 86400, FM.home_tz()).date().isoformat()
    assert [d for d in days if d] == [want]


def test_school_day_status_is_no_basis_for_a_course_time():
    # Red if: knowing only that school is open that day it states a class time
    msgs = [dict(m, text="Mia 明天钢琴课几点") if m["id"] == "om_q" else m for m in thread("grandma")]
    reads = {"answer": "", "reads": [{"cap": "school.day_status", "args": {"date": "2027-01-04"}}]}
    model = Model(answers=(reads, {"answer": "钢琴课下午4点上课。", "reads": []}, {"answer": "奶奶,这个我这会儿没查到。", "reads": []}))
    fs = FakeFs(msgs)
    R.process(mk("grandma"), deps(fs, model, Tell()))
    assert [t for _, t, _ in fs.sent] == ["奶奶,这个我这会儿没查到。"]


def test_detail_card_category_is_system_only_and_verbatim():
    # Red if: the detail card goes via Elsa / to Sam / gets reworded into plain language
    c = notifycat.load().categories[R.TELL_CATEGORY]
    assert c.verbatim and c.bot == "system" and c.feishu_to == "dm" and not c.notify_sam
    assert R.TELL_CATEGORY not in ownerdm.verbatim_categories()          # the shared relay entry ⛔ can send it


# ------------------------------------------------------------------ sent directly in the main chat (no thread)

def _top_level(who="grandma", chat="oc_p2p", ask_chat="oc_p2p", ago=300):
    """A question in the main chat gets a reply, later a new message says 「不对」: not the same thread. → intervention case."""
    kw = dict(bot="elsa", pkind="feishu", sender=IDS[who], actor=who, chat_type="p2p")
    H.observe(thread="om_q", mid="om_q", text=ASKED, chat_id=ask_chat, now=NOW - 120 - ago, **kw)
    H.turn_done(thread="om_q", mid="om_q", actor=who, reply=WRONG, now=NOW - 100 - ago)
    case = H.observe(thread="om_u", mid="om_u", text=UNHAPPY, chat_id=chat, now=NOW - 120, **kw)
    H.turn_done(thread="om_u", mid="om_u", actor=who, reply="我再看看。", now=NOW - 60)
    return case


def test_top_level_complaint_uses_the_last_exchange():
    # Red if: without a thread the complained-about message can't be read → grandma never gets the correction
    fs, tell = FakeFs([]), Tell()
    assert R.process(_top_level(), deps(fs, Model(), tell)) == "filed"
    assert [(m, t) for m, t, _ in fs.sent] == [("om_u", FIXED)]
    assert ASKED in tell.sent[0][1] and WRONG in tell.sent[0][1]


def test_top_level_complaint_sent_before_the_reply_arrived_borrows_nothing():
    # Red if: 「不对」 was said before the reply went out, so that reply isn't the complained-about one
    kw = dict(bot="elsa", pkind="feishu", sender=IDS["sam"], actor="sam", chat_type="p2p", chat_id="oc_p2p")
    H.observe(thread="om_q", mid="om_q", text=ASKED, now=NOW - 200, **kw)
    H.turn_done(thread="om_q", mid="om_q", actor="sam", reply=WRONG, now=NOW - 10)
    case = H.observe(thread="om_u", mid="om_u", text=UNHAPPY, now=NOW - 120, **kw)
    assert R.process(case, deps(FakeFs([]), Model(), Tell())) == "lost"


def test_two_top_level_complaints_about_one_answer_are_one_ticket():
    # Red if: two 「不对」 about one answer send the correction twice
    first, fs = _top_level(), FakeFs([])
    R.process(first, deps(fs, Model(), Tell()))
    again = H.observe(thread="om_u2", mid="om_u2", text=UNHAPPY, bot="elsa", pkind="feishu", sender=IDS["grandma"],
                      actor="grandma", chat_type="p2p", chat_id="oc_p2p", now=NOW - 50)
    H.turn_done(thread="om_u2", mid="om_u2", actor="grandma", reply="我再看看。", now=NOW - 20)
    assert R.process(again, deps(fs, Model(), Tell())) == "dup"      # still the same wrong answer, ⛔ take 「我再看看」 as the wrong one
    assert [t for _, t, _ in fs.sent] == [FIXED]


@pytest.mark.parametrize("kw", [dict(ask_chat="oc_other"), dict(ago=S.LOOKBACK_S + 600)])
def test_top_level_complaint_never_borrows_another_chat_or_old_turn(kw):
    # Red if: an exchange from another chat / long ago is used as context (1:1 content into a group); if unsure only Alex is told
    fs, tell = FakeFs([]), Tell()
    assert R.process(_top_level(**kw), deps(fs, Model(), tell)) == "lost"
    assert fs.sent == [] and "话题里找不到" in tell.sent[0][1]


# ------------------------------------------------------------------ review follow-ups

def test_grandma_task_skips_backends_that_cannot_turn_search_off():
    # Red if: agy can't turn its search off, and her thread / lookup results go to it
    model = Model()
    R.process(mk("grandma"), deps(FakeFs(thread("grandma")), model, Tell()))
    assert model.tasks[0].no_search is True and model.tasks[0].web is False
    other = Model()
    msgs = [dict(m, id="om_t") if m["id"] == "om_u" else m for m in thread("sam")]
    R.process(mk("sam", mid="om_t"), deps(FakeFs(msgs), other, Tell()))
    assert other.tasks[0].no_search is False


def test_clock_time_needs_more_than_school_open():
    # Red if: knowing only that school is open that day it invents a dismissal time
    msgs = [dict(m, text="Mia 明天几点放学") if m["id"] == "om_q" else m for m in thread("sam")]
    fs = FakeFs(msgs)
    model = Model(answers=({"answer": "明天下午3点放学。", "reads": []}, {"answer": "明天要上学,几点放学没查到。", "reads": []}))
    R.process(mk("sam"), deps(fs, model, Tell()))
    assert [t for _, t, _ in fs.sent] == ["明天要上学,几点放学没查到。"]


@pytest.mark.parametrize("text,bad", [("我没查到下周一要不要上学。", False), ("这个我查不到,您别急。", False),
                                      ("我没查到通知,但是下周一要上学。", True), ("不确定,大概3点放学。", True)])
def test_honest_not_found_is_not_a_claim(text, bad):
    # Red if: honestly saying "not found" is rejected as a claim → nothing can be sent when the calendar is unreadable
    assert FM.unsupported(text) is bad


def test_already_right_quote_that_contradicts_calendar_is_not_accepted():
    # Red if: the later message is still wrong yet quoted as "already correct"
    wrong_again = "下周一还是放假,不用上学。"
    msgs = [dict(m, text=wrong_again) if m["id"] == "om_after" else m for m in thread("sam")]
    fs = FakeFs(msgs)
    model = Model(answers=({"answer": wrong_again, "already_correct": True, "reads": []}, {"answer": FIXED, "reads": []}))
    R.process(mk("sam"), deps(fs, model, Tell()))
    assert [t for _, t, _ in fs.sent] == [FIXED]


@pytest.mark.parametrize("junk", [True, 42, ["下周一要上学"]])
def test_non_text_answer_is_never_sent(junk):
    fs = FakeFs(thread("sam"))
    R.process(mk("sam"), deps(fs, Model(answers=({"answer": junk, "reads": []}, {"answer": FIXED, "reads": []})), Tell()))
    assert [t for _, t, _ in fs.sent] == [FIXED]


def test_answer_prompt_names_the_question_and_the_wrong_reply_even_when_old():
    # Red if: much chat follows and only the tail is included → the model never sees the question
    msgs = thread("sam")[:2] + [{"id": f"om_x{i}", "from_bot": bool(i % 2), "text": f"别的事{i}", "sender": IDS["sam"]}
                                 for i in range(30)] + thread("sam")[2:]
    model = Model()
    case = S.update(mk("sam")["id"], aimed="om_a")
    R.process(case, deps(FakeFs(msgs), model, Tell()))
    [p] = model.prompts("doctor-answer")
    assert f"原来问的】\n{ASKED}" in p and f"被不满的那条回复】\n{WRONG}" in p


def test_reply_target_that_cannot_be_read_is_not_swapped_for_another():
    # Red if: the target can't be read and the last one is corrected instead
    fs, tell = FakeFs(thread("sam")), Tell()
    case = S.update(mk("sam")["id"], aimed="om_gone")
    assert R.process(case, deps(fs, Model(), tell)) == "lost"
    assert fs.sent == [] and tell.sent


def test_reply_to_own_question_means_the_answer_right_after_it():
    msgs = thread("sam")[:2] + [{"id": "om_a2", "from_bot": True, "text": "另外钢琴课照常。"}] + thread("sam")[2:]
    assert R.pick_target({"aimed": "om_q"}, msgs[:3])["id"] == "om_a"


def test_decided_answer_survives_the_question_scrolling_away():
    # Red if: the answer is ready, the question scrolls out of the latest 40 → discarded
    fs = FakeFs([])
    ready = S.update(mk("sam")["id"], fix={"state": "ready", "text": FIXED}, ctx={"question": ASKED, "wrong": WRONG})
    model = Model()
    assert R.process(ready, deps(fs, model, Tell())) == "filed"
    assert [t for _, t, _ in fs.sent] == [FIXED] and WRONG in model.prompts("doctor")[0]


@pytest.mark.parametrize("state,held", [("sent", True), ("unknown", True), ("none", False)])
def test_failed_case_that_already_answered_keeps_its_dedup_key(state, held):
    # Red if: failed root cause releases the key and another 「不对」 sends a second correction
    first = S.update(mk("sam")["id"], status="new", fix={"state": state})
    assert S.claim_key(first["id"], "k") == ""
    S.update(first["id"], status="failed")
    second = mk("sam", mid="om_again")
    assert bool(S.claim_key(second["id"], "k")) is held


def test_weak_complaint_judged_fine_can_still_be_pointed_at_later():
    # Red if: 「为什么会打雷」 once flagged as a complaint can never be pointed at again
    kw = dict(bot="elsa", pkind="feishu", sender=IDS["sam"], actor="sam", chat_type="p2p", chat_id="oc_p2p")
    H.observe(thread="om_p", mid="om_p", text="今天天气", now=NOW - 500, **kw)
    H.turn_done(thread="om_p", mid="om_p", actor="sam", reply="晴。", now=NOW - 490)
    case = H.observe(thread="om_w", mid="om_w", text="为什么会打雷", now=NOW - 400, **kw)
    assert case["level"] == T.WEAK
    H.turn_done(thread="om_w", mid="om_w", actor="sam", reply="云层放电。", now=NOW - 390)
    assert R.process(case, deps(FakeFs([]), Model(judge={"unhappy": False, "why": "普通提问"}), Tell())) != "filed"
    assert S.last_exchange("sam", "oc_p2p", before_ts=NOW - 120, exclude="om_z")["mid"] == "om_w"


def test_family_note_survives_a_read_round_in_diagnosis():
    reads = {**DIAG, "cause": "", "title": "", "reads": [{"cap": "school.calendar_snapshot", "args": {}}]}
    model = Model(diag=(reads, DIAG))
    R.process(mk("sam"), deps(FakeFs(thread("sam")), model, Tell()))
    second = model.prompts("doctor")[1]
    assert f"给Sam的纠正答案:{FIXED}" in second and "代码替你查到的" in second


@pytest.mark.parametrize("first", ["running", RuntimeError("dropped")])
def test_card_still_in_flight_is_queried_with_the_same_request_id(first):
    # Red if: resending with a new id while in flight / after an exception = possibly two cards
    rids = []

    def tell(title, body, rid):
        rids.append(rid)
        if len(rids) == 1:
            if isinstance(first, Exception):
                raise first
            return first
        return "succeeded"
    case = S.update(mk("sam")["id"], status="retry", pending_tell={"status": "capped", "log": "x"})
    for _ in range(3):
        cur = S.get(case["id"])
        if not cur.get("pending_tell"):
            break
        R.tick(deps(FakeFs(thread("sam")), Model(), tell), only=case["id"])
    assert len(rids) == 2 and rids[0] == rids[1]


def test_replay_keeps_the_explicit_reply_target():
    fs = FakeFs(thread("grandma"))
    fs.get_message_raw = lambda mid: {"chat_id": "oc_x", "parent_id": "om_a", "root_id": "om_q"}
    fs.chat_mode = lambda cid: "p2p"
    case, why = H.replay(fs, REG.principals, mid="om_u", thread_id="omt_rp2", now=NOW)
    assert case["aimed"] == "om_a", why


def test_detail_card_has_no_bark_fallback():
    # Red if: Bark fits only part of it, and counting it as sent loses the details
    assert not notifycat.load().categories[R.TELL_CATEGORY].bark_fallback
