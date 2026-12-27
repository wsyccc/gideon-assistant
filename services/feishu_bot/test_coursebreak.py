# -*- coding: utf-8 -*-
"""Extracurricular holiday questions and the local-model fallback.

Replays a case where the local model overflowed its context, fell to a tool-less cloud model and answered
"I cannot access mail or calendar". Model, executor and Feishu are all fake; no network.
"""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from feishu_bot import bot as B
from feishu_bot import coursebreak as CB
from feishu_bot import downflow as DF
from feishu_bot import fallback
from feishu_bot.test_bot import FakeEx, FakeFs, FakeLlm, ev, run
from feishu_bot.test_bot import reg as _reg
from gideon.adapters import flowgraph as FG
from gideon.agents.base import AgentResult
from gideon.core.executor import Outcome
from gideon.core.store import Receipt
from gideon.gateway.llm import LLMUnavailable

reg = _reg           # reuse the fixture
ROOT = Path(__file__).resolve().parents[2]
SAID = "芭蕾课圣诞节放不放假 日历上好像不对 看看 edc 的邮件吧"
NOW = datetime(2026, 12, 16, 11, 24, tzinfo=ZoneInfo("America/Vancouver")).timestamp()
OVERFLOW = "Qwen 不可用:context_overflow(估 61134)"
MADE_UP = "我会用 Lark 邮件和日历技能帮你查。不过我现在无法访问邮箱或日历。"
HINT = ("The Example Dance Centre 2026-08-18 以来发来 12 封邮件,停课 / 放假通知提到:感恩节(2026-10-01 发)、秋假(2026-11-02 发)"
        ";没有圣诞 / 寒假的停课通知。")
NOTICES = {"ok": True, "org": "The Example Dance Centre", "since": "2026-08-18", "matched": 12, "complete": True,
           "winter_notice": False, "hint": HINT, "mentions_winter": [],
           "notices": [{"date": "2026-11-02", "subject": "Fall Break", "topics": ["fall"],
                        "lines": ["The studio is closed November 10-13 for fall break."]}]}
EVENTS = [{"summary": "到达芭蕾课", "start": f"{d}T13:00:00-08:00", "end": f"{d}T14:00:00-08:00"} for d in ("2026-12-19", "2026-12-26", "2027-01-02")]
EVENTS.append({"summary": "钢琴课", "start": "2026-12-26T17:15:00-08:00"})


class CourseEx(FakeEx):
    def __init__(self, reg, *, mail_fails=False):
        super().__init__(reg)
        self.mail_fails = mail_fails

    def execute(self, cid, args, *, principal_kind, principal_id, request_id=None):
        self.calls.append((cid, args, principal_kind, principal_id, request_id))
        res = {"calendar.events": {"events": EVENTS}, "gmail.course_notices": NOTICES}.get(cid, {"ok": True})
        if cid == "gmail.course_notices" and self.mail_fails:
            return Outcome("failed", cid, "搜课程机构邮件这一步失败")
        rec = Receipt(request_id or "", cid, "read", args, principal_kind, principal_id, "succeeded", "", "", result=res)
        return Outcome("succeeded", cid, "ok", receipt=rec)


class Overflow:
    def chat(self, *a, **k):
        raise LLMUnavailable(OVERFLOW)


def replay(reg, tmp_path, monkeypatch, llm, *, deep=None, cloud="", ex=None, text=SAID, fs=None, **kw):
    seen = {"deep": [], "cloud": []}

    def deep_agent(q, ctx, reply, calls, **k):
        seen["deep"].append({"q": q, "ctx": ctx, "calls": list(calls), **k})
        return deep

    def cloud_run(task, chain=None):
        seen["cloud"].append(task)
        return AgentResult(ok=bool(cloud), text=cloud)
    monkeypatch.setattr(B, "DEEP_AGENT", deep_agent)
    monkeypatch.setattr(B, "RUN_AGENT", cloud_run)
    real = B.handle_event

    def fixed(e, **a):
        return real(e, now=lambda: NOW, **a)
    monkeypatch.setattr(B, "handle_event", fixed)
    ex = ex or CourseEx(reg)
    tag, fs, ex = run(ev(text, mid="om_c", **kw), reg, llm, fs=fs, ex=ex, tmp=tmp_path)
    return tag, fs.replies[-1][1], ex, seen


def assert_sourced(out: str):
    assert "感恩节" in out and "秋假" in out and "没有圣诞" in out
    assert "12-19" in out and "12-26" in out and "1-2" in out and "钢琴" not in out
    assert "据邮件" in out and "据家庭日历" in out and not fallback.claims_no_access(out)


class ImgFs(FakeFs):
    def message_resource(self, mid, key):
        return b"\x89PNG\r\n\x1a\n" + b"x" * 10


IMG = [{"mid": "om_c", "key": "img_1"}]


def test_replay_overflow_answers_with_sources_without_any_cloud(reg, tmp_path, monkeypatch):
    # Red check (old code): the tool-less cloud's "cannot access mail or calendar / Lark mail skill" went out as-is; neither calendar nor mail was checked
    tag, out, ex, seen = replay(reg, tmp_path, monkeypatch, Overflow(), deep=MADE_UP, cloud=MADE_UP)
    assert tag == "fallback-course"
    assert_sourced(out)
    assert out.startswith("# 芭蕾课放假查证\n") and out.count("放假查证") == 1     # seen live: the card title became 「据邮件」 / title repeated twice
    assert {"calendar.events", "gmail.course_notices"} <= {c[0] for c in ex.calls}
    assert not seen["deep"] and not seen["cloud"]              # code found everything: do not ask the cloud to spend 5 minutes


def test_deep_gets_materials_and_only_a_matching_reply_is_kept(reg, tmp_path, monkeypatch):
    # with images → the cloud still has to look: it gets what this round found, the check section and the images
    good = "据邮件:机构还没发圣诞停课通知;据家庭日历:12-26 和 1-2 仍有课。"
    tag, out, _, seen = replay(reg, tmp_path, monkeypatch, Overflow(), deep=good, fs=ImgFs(), images=IMG)
    assert tag == "fallback-cloud" and out == good and not seen["cloud"]
    got = seen["deep"][0]
    assert [c["capability"] for c in got["calls"]] == ["calendar.events", "gmail.course_notices"]
    assert "课程放假查证" in got["ctx"] and HINT in got["ctx"] and len(got["images"]) == 1
    accept = got["accept"]

    def verdict(answer):
        return accept(answer, type("Deep", (), {"sure": True, "answer": answer, "best_guess": "", "evidence": []})())
    assert not verdict(MADE_UP) and not verdict("圣诞 12-21 到 1-3 停课。") and verdict(good)


def test_local_model_gets_evidence_and_wrong_answer_is_replaced(reg, tmp_path, monkeypatch):
    # local model is up but says the opposite (invents a holiday) → replaced by the code conclusion. Red check: exit not verified
    llm = FakeLlm({"content": "圣诞节肯定放假,12-21 起停两周。"})
    tag, out, _, _ = replay(reg, tmp_path, monkeypatch, llm)
    assert tag == "replied"
    assert_sourced(out)
    assert "课程放假查证" in str(llm.seen[0])


def test_mail_step_failure_is_named(reg, tmp_path, monkeypatch):
    # Red check: a failed mail read reported as "no Christmas notice" or "cannot access mailbox"; or incomplete and the escalation tier not asked
    tag, out, _, seen = replay(reg, tmp_path, monkeypatch, Overflow(), ex=CourseEx(reg, mail_fails=True), cloud=MADE_UP)
    assert seen["deep"] and seen["deep"][0]["calls"][1]["status"] == "failed"
    assert "机构邮件这一步没查成" in out and "没有圣诞" not in out and "12-26" in out
    assert not fallback.claims_no_access(out)


def test_images_go_to_the_cloud(reg, tmp_path, monkeypatch):
    # the fallback could not see photos. Red check: fallback passes no images
    sent = {}

    def keep(task, chain=None):
        sent["images"] = [Path(p).read_bytes()[:4] for p in task.images]
        return AgentResult(ok=True, text="照片里是一张课表。")
    monkeypatch.setattr(B, "DEEP_AGENT", lambda *a, **k: None)
    monkeypatch.setattr(B, "RUN_AGENT", keep)
    tag, fs, _ = run(ev("这张照片是啥", mid="om_i", images=[{"mid": "om_i", "key": "img_1"}]), reg, Overflow(), fs=ImgFs(), tmp=tmp_path)
    assert tag == "fallback-cloud" and sent["images"] == [b"\x89PNG"] and fs.replies[-1][1] == "照片里是一张课表。"


def test_detect_and_window():
    assert CB.detect(SAID).key == "ballet" and CB.detect("芭蕾课圣诞放不放假").key == "ballet"
    assert CB.detect("这周芭蕾课还上课吗").key == "ballet" and CB.detect("看看 EDC 的邮件").key == "ballet"
    for no in ("芭蕾课几点", "学校圣诞放假吗", "钢琴课圣诞放假吗", ""):
        assert CB.detect(no) is None, no
    assert CB.window("圣诞节放假吗", date(2026, 12, 16))[:2] == (date(2026, 12, 18), date(2027, 1, 5))
    assert CB.window("圣诞节放假吗", date(2027, 1, 2))[:2] == (date(2027, 1, 2), date(2027, 1, 5))
    assert CB.window("春假停课吗", date(2026, 12, 16))[0] == date(2027, 3, 6)
    assert CB.window("最近停课吗", date(2026, 12, 16))[:2] == (date(2026, 12, 16), date(2027, 2, 14))


def test_specific_date_is_looked_up_even_if_past():
    # Red check: only season words recognised and the start moved to today → asking on 12-24 about 「12月20日停课了吗」 misses that day
    assert CB.window("12 月 20 日芭蕾停课了吗", date(2026, 12, 24)) == (date(2026, 12, 20), date(2026, 12, 20), "你问的日子", True)
    assert CB.window("12/20 和 1月2号还上课吗", date(2026, 12, 24))[:2] == (date(2026, 12, 20), date(2027, 1, 2))
    assert CB.window("10月10日停课吗", date(2026, 12, 24))[3] is False


def test_still_on_is_not_the_same_as_not_announced():
    # Red check: 「没有停课,照常上课」 passed as 「机构还没发通知」
    data = {"winter": True, "mail": {"complete": True, "winter_notice": False}, "answer": "代码结论"}
    for bad in ("没有停课,照常上课。", "圣诞期间没有放假,照常上课。"):
        assert CB.guard(bad, data) == "代码结论", bad
    for good in ("机构还没发圣诞停课通知。", "邮件里没有圣诞停课的通知。", "暂时没收到通知,也没提放假安排。", "邮件没提到圣诞放假。"):
        assert CB.guard(good, data) == good, good


def test_relative_dates_and_summer_span():
    # Red check: 「这周」 looks 60 days ahead; the summer window exceeds the 62 days one calendar query allows and the executor refuses
    today = date(2026, 12, 16)                                   # Wednesday
    assert CB.window("这周芭蕾课还上课吗", today)[:2] == (today, date(2026, 12, 20))
    assert CB.window("下周停课吗", today)[:2] == (date(2026, 12, 21), date(2026, 12, 27))
    assert CB.window("明天上课吗", today)[:2] == (date(2026, 12, 17), date(2026, 12, 17))
    lo, hi = CB.window("暑假停课吗", today)[:2]
    assert (hi - lo).days + 1 <= 62


def test_last_years_winter_notice_does_not_answer_next_christmas():
    # Red check: asking in January about the next Christmas quotes the notice of the one just past
    old = {**NOTICES, "winter_notice": True,
           "notices": [{"date": "2026-12-22", "subject": "Happy Holidays", "topics": ["winter"], "lines": ["closed Dec 22 to Jan 3"]}]}
    data = CB.collect(CB.detect(SAID), SAID, today=date(2027, 1, 8), owner=True,
                      run=lambda c, p: old if c == "gmail.course_notices" else {"events": []})
    assert data["mail"]["winter_notice"] is False and "没有圣诞 / 寒假的停课通知" in data["answer"]


def test_reply_must_not_contradict_the_notice():
    have = {"winter": True, "mail": {"complete": True, "winter_notice": True}, "answer": "代码结论"}
    none = {"winter": True, "mail": {"complete": True, "winter_notice": False}, "answer": "代码结论"}
    assert CB.guard("圣诞期间照常上课。", have) == "代码结论" and CB.guard("12-22 起停课,1-9 起照常上课。", have) != "代码结论"
    assert CB.guard("还没收到通知,但 12 月 24 日肯定停课。", none) == "代码结论"
    assert CB.guard("还没收到通知,不一定停课。", none) != "代码结论"


def test_private_reads_never_leave_with_the_materials():
    # Red check: locally read private Feishu messages go into the cloud prompt with the fallback
    from feishu_bot import deepanswer as DA
    calls = [{"capability": "feishu.recent_threads", "args": "{}", "status": "succeeded",
              "result": {"receipt": {"result": {"threads": ["私聊原文SECRET"]}}}}]
    assert "SECRET" not in DA.tried_text(calls)


def test_group_question_does_not_read_owner_mail(reg, tmp_path, monkeypatch):
    # Red check: a cancellation question in a group pastes mail sentences into the group
    llm = FakeLlm({"content": "看下机构通知。"})
    _, _, ex, _ = replay(reg, tmp_path, monkeypatch, llm, chat_type="group", chat_id="oc_family", mentions_bot=True)
    assert not [c for c in ex.calls if c[0] == "gmail.course_notices"]
    # calls by the model / escalation tier are refused too; other capabilities work as usual
    gate = CB.GroupExecutor(CourseEx(reg))
    kw = {"principal_kind": "feishu", "principal_id": "x"}
    assert gate.execute("gmail.course_notices", {"course": "芭蕾"}, **kw).status == "failed" and gate.reg is reg
    assert gate.execute("calendar.events", {}, **kw).status == "succeeded"


def test_mail_in_materials_keeps_search_only_backends_out(reg, tmp_path, monkeypatch):
    # Red check: provider mail sentences reach the backend whose web search cannot be turned off
    _, _, _, seen = replay(reg, tmp_path, monkeypatch, Overflow(), fs=ImgFs(), images=IMG)
    assert seen["cloud"] and all(t.no_search for t in seen["cloud"])
    from feishu_bot import deepanswer as DA
    assert DA.private([{"capability": "gmail.course_notices"}]) and not DA.private([{"capability": "calendar.events"}])
    hidden = DA.tried_text([{"capability": "idle.scrub_text", "args": '{"text": "SECRET"}', "status": "succeeded"}])
    assert "SECRET" not in hidden


def test_notice_lines_in_the_prompt_alone_keep_search_backends_out():
    # Red check: normal escalation only looks at r.calls; pre-read mail sentences in the prompt still go to agy
    sent = []
    block = CB.collect(CB.detect(SAID), SAID, today=date(2026, 12, 16), owner=True,
                       run=lambda c, p: NOTICES if c == "gmail.course_notices" else {"events": EVENTS})["block"]
    fallback.cloud_answer(block, lambda task, chain=None: sent.append(task.no_search) or AgentResult(ok=True, text="好"))
    from feishu_bot import deepanswer as DA
    DA.escalate("x", block, "y", [], reg=type("R", (), {"capabilities": ()})(),
                run=lambda task, chain=None: sent.append(task.no_search) or AgentResult(ok=False))
    assert sent == [True, True]


def test_cloud_backend_that_claims_no_access_falls_to_the_next():
    seen = []

    def runner(task, chain=None):
        seen.append(chain)
        return AgentResult(ok=True, backend=chain[0], text=MADE_UP if chain[0] == "codex" else "照片里是课表。")
    assert fallback.cloud_answer("x", runner) == "照片里是课表。" and seen == [("codex", "agy", "claude"), ("agy", "claude")]


def test_thread_photos_are_attached(reg):
    # Red check: taking thread_messages' "count" as the quote list
    class Threaded(ImgFs):
        def thread_items(self, tid):
            return [{"message_id": "om_old", "msg_type": "image", "sender": {"id": "ou_me", "sender_type": "user"},
                     "body": {"content": '{"image_key": "img_old"}'}},
                    {"message_id": "om_other", "msg_type": "image", "sender": {"id": "ou_else", "sender_type": "user"},
                     "body": {"content": '{"image_key": "img_else"}'}}]
    got = []
    fs = Threaded()
    fs.message_resource = lambda mid, key: got.append(key) or b"\x89PNG\r\n\x1a\n"
    with DF.images_of(fs, {"thread_id": "omt", "sender": "ou_me", "images": [{"mid": "om_now", "key": "img_now"}]}) as paths:
        assert len(paths) == 2
    assert got == ["img_old", "img_now"]


def test_partial_mail_read_is_not_complete(reg, tmp_path, monkeypatch):
    # Red check: incompletely read mail treated as complete, skipping the escalation tier
    ex = CourseEx(reg)
    monkeypatch.setitem(NOTICES, "complete", False)
    _, _, _, seen = replay(reg, tmp_path, monkeypatch, Overflow(), ex=ex)
    assert seen["deep"]


def test_non_owner_never_reads_mail():
    seen = []
    data = CB.collect(CB.detect(SAID), SAID, today=date(2026, 12, 16), owner=False,
                      run=lambda c, p: seen.append(c) or {"events": EVENTS})
    assert seen == ["calendar.events"] and "只有他问时才查" in data["answer"] and "没有圣诞" not in data["answer"]


def test_no_access_wording():
    for bad in (MADE_UP, "我现在无法访问邮箱或日历", "我看不到照片", "我没有权限查看你的邮件"):
        assert fallback.claims_no_access(bad), bad
    for fine in ("邮件里没有圣诞停课通知", "日历上 12-26 有课", "机构邮件这一步没查成(超时)"):
        assert not fallback.claims_no_access(fine), fine


# ---------------- fallback graph: walk every edge once ----------------
def test_downflow_every_edge():
    def boom():
        raise RuntimeError("x")

    assert DF.run(deep_fn=lambda: "深", plain_fn=boom, calls=[]) == ("深", "deep")
    assert DF.run(deep_fn=None, plain_fn=lambda: "浅", calls=[]) == ("浅", "plain")
    assert DF.run(deep_fn=lambda: None, plain_fn=lambda: "浅", calls=[]) == ("浅", "plain")
    def said():
        return "看图说话"

    assert DF.run(deep_fn=lambda: MADE_UP, plain_fn=said, code_answer="代码结论", settled=True, calls=[]) == ("代码结论", "code")
    assert DF.run(deep_fn=None, plain_fn=said, code_answer="代码结论", settled=True, calls=[]) == ("代码结论", "code")
    # with images (settled=False): if the escalation tier fails, a cloud that can see images must still try; red check: skipped because a code conclusion exists
    assert DF.run(deep_fn=lambda: None, plain_fn=said, code_answer="代码结论", settled=False, calls=[]) == ("看图说话", "plain")
    assert DF.run(deep_fn=None, plain_fn=boom, code_answer="代码结论", settled=False, calls=[]) == ("代码结论", "code")
    assert DF.run(deep_fn=boom, plain_fn=lambda: "", calls=[]) == (fallback.GIVEUP, "giveup")
    calls = [{"capability": "calendar.events", "status": "succeeded"}, {"capability": "gmail.course_notices", "status": "failed"}]
    out, how = DF.run(deep_fn=None, plain_fn=lambda: MADE_UP, calls=calls, step=DF.step_text(OVERFLOW))
    assert how == "giveup" and "装不下断了" in out and "已经查到的" in out and "没查成的" in out and "context" not in out


def test_downflow_graph_covers_routes_and_doc():
    g = DF.build()
    paths = [["pick", "deep"], ["pick", "plain"], ["pick", "code"], ["pick", "deep", "plain", "code"], ["pick", "deep", "code"]]
    assert FG.missing_edges(g, paths) == []
    assert FG.doc_problem(g, ROOT / "docs" / "design" / "course-notices.md", DF.FLOW) is None
