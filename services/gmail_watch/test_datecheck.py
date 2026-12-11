# -*- coding: utf-8 -*-
"""Summary dates must be found in the source. Replays a Google Device Access Pub/Sub migration mail (the card said
"明年11月30日", i.e. next year). Model / push / calendar are injected fakes (network sealed). Summary fixtures and
assertions are Chinese because pushes are Chinese."""
from __future__ import annotations

import importlib.util
from datetime import date
from pathlib import Path

HERE = Path(__file__).parent
spec = importlib.util.spec_from_file_location("gmail_watch_dc", HERE / "watch.py")
W = importlib.util.module_from_spec(spec)
spec.loader.exec_module(W)
DC = W.DC
TODAY = date(2026, 11, 5)

# source text (googlehome@google.com, read-only fetch; body excerpt verbatim)
SUBJ = "[Reminder: Action Required] Mandatory Migration to Self-Hosted Pub/Sub Topics by November 30, 2026"
BODY = """To Device Access Partners and Developers,
This is a reminder about the email we sent you on September 26th, 2026.
Google will stop supporting Google-hosted Cloud Pub/Sub topics for Device
Access on November 30, 2026. If your integration still uses a topic
formatted as projects/sdm-prod/topics/enterprise-<project-id>, you need to
move to a Pub/Sub topic in your own Google Cloud project before that date.
What happens if you don't migrate
After November 30, 2026, we will stop publishing events to Google-hosted
topics.
(c) 2026 Google LLC, 1600 Amphitheatre Parkway, Mountain View, CA 94043"""
H = {"from_name": "Google Home", "from_addr": "googlehome@google.com", "subject": SUBJ, "date": "Thu, 05 Nov 2026 15:11:56 -0800",
     "message_id": "<pubsub@google.com>", "bulk": False}
HINTS = {"child_sender": False, "child_kw": False, "known_org": False, "sent_before": False}
# the model output shape on the incident: relative "明年" (next year) + a deadline one year off
BAD = {"kind": "action", "child_related": False, "title": "Google Device Access Pub/Sub 迁移截止", "org": "Google Device Access",
       "summary": "Google 要求明年 11 月 30 日前把 Pub/Sub 主题迁到自己的 GCP 项目。", "key": ["截止:明年 11 月 30 日"],
       "todo": ["明年 11 月 30 日前完成迁移"], "deadline": "2027-11-30", "links": [], "calendar": {"action": "none"}}


def body(text=BODY):
    return {"text": text, "attachments": []}


def run_one(verdicts, h=H, text=BODY, today=TODAY, child=False):
    """Run handle_one once; verdicts are returned by successive model calls. → (result, pushes, prompts, calendar writes)."""
    pushes, prompts, cals = [], [], []
    seq = list(verdicts)

    def classify(prompt, images=()):
        prompts.append(prompt)
        return seq.pop(0) if len(seq) > 1 else seq[0]

    def push(title, text_, rid, images=(), skip=(), actors=("alex",), mail=None):
        pushes.append((title, text_))
        return {a: "succeeded" for a in actors}
    state = {"seen": [], "sent": {}, "known": {h["from_addr"]: False}, "cal": {}, "seen_dom": {}}
    conf = {"child": {"domains": ["school.ca"] if child else []}}
    res = W.handle_one(h, body(text), conf, state, today, c=None, classify=classify, web=lambda q: "", push=push,
                       cal_write=lambda p, r: (cals.append(p), ("succeeded", "ok"))[1])
    return res, pushes, prompts, cals


def test_replay_pubsub_mail_year_fixed_to_original_and_soon_deadline_in_todo():
    # Red if: the date gate is removed (analyze does not call date_gate) → the card still says "明年11月30日" / deadline 2027-11-30;
    # or a near deadline (≤30 days) is not added to the to-dos / no calendar-reminder suggestion
    res, pushes, prompts, _ = run_one([BAD])
    assert res[0] == "pushed"
    title, text = pushes[0]
    assert "明年" not in text and "2027" not in text
    assert "2026 年 11 月 30 日" in text and "截止:2026-11-30(还有 25 天)" in text
    assert "2026-11-30 前办完(还有 25 天)" in text.split("要你做:")[1]
    assert "建议加日历提醒(截止还有 25 天" in text
    assert "日期核对没过" not in text and len(prompts) == 1          # month-day found = code corrects the year, no re-ask needed
    assert "带原文年份" in prompts[0]


def test_summary_date_not_in_source_is_blocked():
    # Red if: check passes a date not in the source (_resolve reports no problem) → the card pushes "due Dec 15" as fact with a deadline line;
    # or the re-ask lacks the check notes
    bad = {**BAD, "summary": "要在 12 月 15 日前迁移。", "key": [], "todo": ["迁移"], "deadline": "2026-12-15"}
    res, pushes, prompts, _ = run_one([bad])
    assert res[0] == "pushed" and len(prompts) == 2 and "日期核对没过" in prompts[1]
    text = pushes[0][1]
    assert "截止:" not in text and "⚠ 日期核对没过" in text and DC.UNVERIFIED in text


def test_retry_with_feedback_takes_corrected_answer():
    # Red if: the better re-ask answer is not used → the push still carries the failed check
    bad = {**BAD, "summary": "要在 12 月 15 日前迁移。", "deadline": "2026-12-15"}
    good = {**BAD, "summary": "2026 年 11 月 30 日前迁移。", "key": [], "todo": [], "deadline": "2026-11-30"}
    res, pushes, prompts, _ = run_one([bad, good])
    assert len(prompts) == 2 and "⚠" not in pushes[0][1] and "截止:2026-11-30" in pushes[0][1]


def test_calendar_date_not_in_source_downgraded_to_suggest():
    # Red if: a calendar date failing the check is still auto-written on create/high
    v = {**BAD, "deadline": "", "child_related": True, "summary": "钢琴课", "key": [], "todo": [],
         "calendar": {"action": "create", "confidence": "high", "title": "钢琴课", "date": "2026-11-20", "start": "14:15"}}
    h = {**H, "from_addr": "t@school.ca", "subject": "Piano"}
    _, pushes, _, cals = run_one([v], h=h, text="Piano lesson on Nov 2 at 2:15pm", child=True)
    assert cals == [] and "建议加入家庭出行日历" in pushes[0][1]
    v2 = {**v, "calendar": {**v["calendar"], "date": "2026-11-12"}}
    _, _, _, cals2 = run_one([v2], h=h, text="Piano lesson on Nov 12 at 2:15pm", child=True)
    assert cals2 and cals2[0]["date"] == "2026-11-12"


def test_source_relative_words_and_formats():
    # Red if: source phrases like "tomorrow / Friday / 11/30 / 30 November" are not expanded → valid model conversions are blocked
    src = DC.source_dates("Pick-up tomorrow; concert this Friday; form due 11/30; 30 November 2026; 2026-12-01", date(2026, 11, 5))
    for d in [(2026, 11, 6), (None, 11, 30), (2026, 11, 30), (2026, 12, 1)]:
        assert d in src
    assert (None, 12, 25) not in src


def test_fix_text_relative_month_and_year_rewritten_absolute():
    # Red if: "这个月30号" / "下个月1日" / "明年11月30日" (30th this month / 1st next month / next year Nov 30) are not made absolute, or the year is not corrected from the source
    src = DC.source_dates(BODY + " starts December 1", date(2026, 11, 5))
    t, probs, fixes = DC.fix_text("这个月 30 号截止;下个月 1 日开始;明年 11 月 30 日;2027-11-30", src, TODAY)
    assert probs == [] and t == "2026 年 11 月 30 日截止;2026 年 12 月 1 日开始;2026 年 11 月 30 日;2026-11-30"
    _, probs2, _ = DC.fix_text("1 月 9 日开会", src, TODAY)
    assert probs2 and "找不到" in probs2[0]


def test_review_round1_edge_cases():
    # Red if: ① source "明年11月30日" is treated as yearless and moved to this year; ② Feb 29 without a nearby leap year crashes min() in _nearest_year;
    # ③ day-first English dates like "30 December 2026" in the summary are not checked; ④ a calendar date 20261130 bypasses the check and is auto-written
    sent = date(2026, 11, 5)
    src = DC.source_dates("截止:明年 11 月 30 日", sent)
    assert (2027, 11, 30) in src and (None, 11, 30) not in src
    t, probs, _ = DC.fix_text("2027 年 11 月 30 日", src, TODAY)
    assert probs == [] and t == "2027 年 11 月 30 日"
    _, probs, _ = DC.fix_text("2 月 29 日", DC.source_dates("Feb 29", None), date(2026, 11, 5))
    assert probs and "附近没有" in probs[0]
    t, probs, _ = DC.fix_text("30 December 2026 开会", DC.source_dates(BODY, sent), TODAY)
    assert probs and DC.UNVERIFIED in t
    v = {"calendar": {"action": "create", "confidence": "high", "title": "x", "date": "20261130", "start": "10:00"}}
    out, probs, _ = DC.check(v, BODY, TODAY, sent)
    assert probs and out["calendar"]["confidence"] == "low"


def test_review_round2_send_day_not_source_and_relative_days_checked():
    # Red if: the send date always counts as a source date (an invented same-day event passes and is auto-written); summary "明天" ("tomorrow") is not made absolute / checked
    sent = date(2026, 11, 5)
    assert DC.source_dates("hello", sent) == set()
    t, probs, _ = DC.fix_text("明天交表", DC.source_dates("Form due tomorrow", sent), sent)
    assert probs == [] and t == "2026 年 11 月 6 日交表"
    _, probs, _ = DC.fix_text("后天开会", DC.source_dates("hello", sent), sent)
    assert probs
    assert DC.fix_text("Google 今天发来提醒", set(), sent)[1] == []


def test_review_round3_deadline_format_weekday_window_dm_slash_rel_month():
    # Red if: deadline 20261130 is pushed; source "Friday" also matches the Friday after next; summary 30/11/2026 skips the check; source "下个月30日" not expanded
    sent = date(2026, 11, 5)
    out, probs, _ = DC.check({"deadline": "20261130"}, BODY, TODAY, sent)
    assert probs and out["deadline"] == ""
    src = DC.source_dates("concert Friday", sent)
    assert (2026, 11, 6) in src and (2026, 11, 13) not in src
    t, probs, _ = DC.fix_text("30/11/2026 截止", DC.source_dates(BODY, sent), TODAY)
    assert probs == [] and t.startswith("2026-11-30")
    assert DC.fix_text("31/12/2026 截止", DC.source_dates(BODY, sent), TODAY)[1]
    assert (2026, 12, 30) in DC.source_dates("下个月 30 日截止", sent)


def test_review_round4_next_weekday_covers_following_week():
    # Red if: "next Friday" / "下周五" only match within 7 days, so next Friday (8 days later) sent on a Thursday is blocked
    sent = date(2026, 11, 5)                                  # Thursday
    assert (2026, 11, 13) in DC.source_dates("due next Friday", sent)
    assert (2026, 11, 13) in DC.source_dates("下周五交", sent)
    assert (2026, 11, 13) not in DC.source_dates("due Friday", sent)
    assert (2026, 11, 6) not in DC.source_dates("下周五交", sent)          # 下周五 (next week's Friday) ≠ tomorrow's Friday


def test_review_round6_double_prefix_not_matched_inside():
    # Red if: "下周五" / "下个月30日" / "周五" (next Friday / 30th next month / Friday) are cut out of "下下周五" / "下下个月30日"
    # (Friday after next / 30th of the month after next), so a date one week / month early counts as supported
    sent = date(2026, 11, 5)
    src = DC.source_dates("下下周五开会;下下个月 30 日截止", sent)
    assert not {(2026, 11, 6), (2026, 11, 13), (2026, 12, 30)} & src
    assert {(2026, 11, 20), (2027, 1, 30)} <= src                           # 下下周五 / 下下个月30日 computed correctly from the send date
    t, probs, _ = DC.fix_text("下下个月 30 日截止", set(), sent)               # the summary side is checked too, not skipped wholesale
    assert probs and DC.UNVERIFIED in t


def test_same_month_day_with_two_years_is_ambiguous_not_guessed():
    # Red if: a long newsletter has "December 7 concert" early (yearless = nearest 2026) and "December 7, 2027 parent meeting" later —
    # when the summary says 2026 or no year it is unclear which is meant, ⛔ never pick a year for it;
    # a summary copying the stated 2027 passes; a yearless subject + the same year in the body is not ambiguous; a source with only the stated year is corrected as before
    src = "Winter concert on December 7 at 6pm. ... Parent night: December 7, 2027."
    today = date(2026, 11, 30)
    for summ in ("活动 2026 年 12 月 7 日", "活动 12 月 7 日"):
        _, probs, _ = DC.check({"summary": summ}, src, today)
        assert probs and "分不出" in probs[0], summ
    copied, p0, _ = DC.check({"summary": "夏令营 2027 年 7 月 7 日"}, "July 7 Summer Camp\nCamp starts July 7, 2027.", today)
    assert p0 == [] and "2027 年 7 月 7 日" in copied["summary"]
    same, p2, _ = DC.check({"summary": "音乐会 12 月 7 日"}, "Concert December 7\nConcert on December 7, 2026 at 6pm", today)
    assert p2 == [] and "2026 年 12 月 7 日" in same["summary"]
    only, p3, _ = DC.check({"summary": "晚会 2026 年 12 月 7 日"}, "Gala on December 7, 2027.", today)
    assert p3 == [] and "2027 年 7 月 7 日" not in only["summary"] and "2027 年 12 月 7 日" in only["summary"]
    _, p4, _ = DC.check({"summary": "报名截止 2 月 29 日"}, "Sign up by February 29. Last gala was February 29, 2024.", today)
    assert p4 and "定不了" in p4[0]                              # no nearby leap year: ⛔ do not apply 2024 to the yearless deadline
