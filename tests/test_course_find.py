# -*- coding: utf-8 -*-
"""Extracurricular / community course lookup. Regression source: asked twice "is there still a skating class this Sunday
at 12:45?", the assistant once answered from the school calendar ("no school on weekends") and once read only one week of
the calendar and said "not sure yet". The fake family calendar mirrors the real read-back shape (a skating series weekly on
Sundays 12:45 from 2027-01-10, ballet / piano / art, three MyCity community courses, school-day blocks). Calendar / MyCity
snapshot / Gmail are all fakes (outbound network is sealed). Questions, titles and replies are Chinese by design."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta

import pytest

from gideon.connectors import course_find as CF
from gideon.core.executor import BeforeEffectError
from gideon.timeutil import home_tz
from tests.test_connectors import Ctx, fake_run, payload_of

ASKED = date(2026, 12, 5)        # asked on Saturday evening
# The original question, verbatim, as sent twice in the chat
ORIGINAL = ["这周日中午12:45，Mia还有没有滑冰课？", "这周日中午12:45，Mia还有没有滑冰课？"]
SKATE = "Mia 滑冰课 Learn to Skate L3-5"
OVAL = "Example City Oval, 100 River Rd, Example City, BC V0X 1A1, Canada"


def _ev(title, d, start, end, uid, loc="", desc=""):
    return {"summary": title, "start": f"{d}T{start}:00-07:00", "end": f"{d}T{end}:00-07:00", "all_day": False, "location": loc,
            "arrangements": [], "description": desc, "uid": uid, "recurrence_id": f"{d} {start}"}


def _weekly(first: date, last: date, skip=()):
    d = first
    while d <= last:
        if d.isoformat() not in skip:
            yield d
        d += timedelta(days=7)


def family_calendar() -> list[dict]:
    """Shape of the family calendar as read back (2026-11-20 ~ 2027-05-25)."""
    evs = []
    d = date(2026, 11, 20)
    while d <= date(2027, 5, 25):
        if d.isoweekday() <= 5:
            evs.append(_ev("EXS", d, "08:25", "14:40", "gideon-schoolday-exs-mth-2026", "Example Christian School Elementary, 200 Birch Rd"))
            evs.append(_ev("After school", d, "15:00", "17:30", "gideon-schoolday-after-2026", "300 Cedar Grove Rd Unit 1, Example City"))
        if d.isoweekday() == 4:
            evs.append(_ev("画画课", d, "15:00", "17:00", "gideon-schoolday-art-2026", "400 Birch Rd, Example City"))
        if d.isoweekday() == 6:
            evs.append(_ev("到达芭蕾课", d, "11:40", "11:50", "hac0dd6b1a77d296a5a548fa7216fd8@google.com", "270 Shoreline Dr, Riverton", "安排：到达"))
            evs.append(_ev("钢琴课", d, "17:15", "17:45", "1C5BC1E3-6E67-44A0-85C1-5000DCCB8246", "500 Willow Lane #1, Example City", "安排：到达"))
        if d.isoweekday() == 7:
            evs.append(_ev("到达教会", d, "11:30", "11:40", "hac065ff683750d3d09b063cec26db9@google.com", "600 Chapel Rd, Example City"))
        d += timedelta(days=1)
    evs.append(_ev("钢琴补课", date(2026, 12, 6), "14:15", "14:45", "gideon-mel-1206-makeup-cal-20261111"))
    for d in _weekly(date(2027, 1, 10), date(2027, 3, 21)):
        evs.append(_ev(SKATE, d, "12:45", "13:15", "gideon-cal-mia-skate-20270110", OVAL, "(由 Gideon 创建)"))
    for title, first, last, skip, hm, uid, loc in (
            ("Mia Cantonese Fun for Preschoolers", date(2027, 1, 9), date(2027, 3, 13), {"2027-02-13"}, ("14:30", "15:30"),
             "gideon-myr-00571659-c845e6d6-v0", "City Centre Community Centre, 5900 Civic Blvd"),
            ("Mia 123, ABC's - Phonics and Math", date(2027, 1, 11), date(2027, 3, 8), {"2027-02-15"}, ("15:45", "16:30"),
             "gideon-myr-00569362-79f01fbc-v0", "Southside Community Hall, 700 Maple Rd"),
            ("Mia Hip Hop", date(2027, 1, 12), date(2027, 3, 9), {"2027-02-16"}, ("16:00", "16:45"),
             "gideon-myr-00575554-76203b35-v0", "Example City Cultural Centre Annex, 7660 Civic Gate")):
        for d in _weekly(first, last, skip):
            evs.append(_ev(title, d, *hm, uid, loc, "MyCity 报名(课号 …)"))
    return sorted(evs, key=lambda e: (e["start"], e["summary"]))


class Reader:
    """Fake calendar: records the requested window; events outside it are invisible (a too-narrow read misses the skating series)."""
    def __init__(self, evs=None, boom=None):
        self.evs, self.boom, self.calls = (family_calendar() if evs is None else evs), boom, []

    def __call__(self, lo: date, hi: date):
        self.calls.append((lo, hi))
        if self.boom:
            raise self.boom
        return [e for e in self.evs if lo.isoformat() <= e["start"][:10] <= hi.isoformat()]


def NO_MYR():
    return {"status": "none", "courses": []}


class Mail:
    def __init__(self, hits=()):
        self.hits, self.calls = list(hits), []

    def __call__(self, terms, days):
        self.calls.append((terms, days))
        return {"status": "ok", "hits": self.hits}


def run(q, *, today=ASKED, reader=None, myr=NO_MYR, mail=None, when=None, conf=None, now=None, owner=True):
    return CF.find(q, read=reader or Reader(), today=today, when=when, mycity=myr, mail=mail or Mail(), conf=conf, now=now, owner=owner)


# ---------------------------------------------------------------- regression: the original question

@pytest.mark.parametrize("q", ORIGINAL, ids=["omt_18715a9f574f1974-20:11", "omt_18715a0c42cf1974-20:19"])
def test_original_question_answers_no_class_this_sunday_and_series_start(q):
    # Red: answered from the school domain (calendar / timetable), read only one week (skating starts 1-10, unseen), or said "not sure"
    reader = Reader()
    res = run(q, reader=reader)
    assert res["found"] is True and res["date"] == "2026-12-06" and res["has_class"] is False
    s = res["series"][0]
    assert s["title"] == SKATE and s["first"] == "2027-01-10" and s["weekdays"] == ["周日"] and s["time"] == "12:45–13:15"
    hint = res["answer_hint"]
    assert "没有滑冰课" in hint and "2027-01-10" in hint and "12:45" in hint and "Example City Oval" in hint and "据家庭日历" in hint
    assert "不确定" not in hint and "周几" not in hint
    assert len(res["series"]) == 1          # piano make-up / ballet / community courses do not leak in


def test_window_covers_at_least_120_days_each_side():
    # Red: window shrinks back to "one week around" or below the accepted 120 days
    reader = Reader()
    run(ORIGINAL[0], reader=reader)
    lo, hi = reader.calls[0]
    assert (ASKED - lo).days >= 120 and (hi - ASKED).days >= 120


def test_check_reply_rejects_the_two_wrong_answers_and_accepts_the_right_one():
    # Red: the outbound gate passes "no school on weekends" / "tell me which weekday" / "maybe not, not checked yet"; or rejects the right answer
    res = run(ORIGINAL[0])
    assert CF.check_reply("学校校历显示周日不上学,也没找到 K2 班的固定安排,你告诉我滑冰课固定周几?", res) == "ask_family"
    assert CF.check_reply("看了前后一周日历,这周日可能没有,但还没查清。", res) == "unsure"
    assert CF.check_reply("学校周末不上学,这周日没有课。", res) == "missed"
    assert CF.check_reply("这周没有,滑冰课 2027-01-10 周日 12:45 才开始,在 Example City Oval(据家庭日历)。", res) == ""
    assert CF.check_reply("这周日没找到滑冰课,1月10日才开始,每周日 12:45。", res) == ""
    assert CF.check_reply(res["answer_hint"], res) == ""


# ---------------------------------------------------------------- course names / synonyms

def test_proper_noun_synonym_finds_english_only_title(tmp_path):
    # Red: synonyms rely only on English names hard-coded in config (proper-noun table "learn skating" -> Learn to Skate not merged), so English-only titles are missed
    conf = tmp_path / "c.toml"
    conf.write_text(CF.CONFIG.read_text(encoding="utf-8").replace('names = ["滑冰", "溜冰", "skating", "skate"]', 'names = ["滑冰"]'), encoding="utf-8")
    proper = tmp_path / "p.toml"
    proper.write_text('[[org]]\nen = "Learn to Skate"\nzh = ["学习滑冰"]\n', encoding="utf-8")
    c = CF.load(str(conf), str(proper))
    assert "Learn to Skate" in c.groups[0].names
    evs = [_ev("Learn to Skate L3-5", d, "12:45", "13:15", "u-skate", OVAL) for d in _weekly(date(2027, 1, 10), date(2027, 3, 21))]
    res = run("这周日还有滑冰课吗", reader=Reader(evs), conf=c)
    assert res["found"] and res["series"][0]["first"] == "2027-01-10"
    none = CF.load(str(conf), str(tmp_path / "missing.toml"))
    assert not run("这周日还有滑冰课吗", reader=Reader(evs), conf=none)["found"]      # unreadable proper-noun table only loses synonyms, does not block


@pytest.mark.parametrize("q,course", [
    ("这周日中午12:45，Mia还有没有滑冰课？", True), ("今天有钢琴课吗", True), ("下周六芭蕾几点", True), ("这周末有社区课吗", True),
    ("MyCity 报的课什么时候开始", True), ("钢琴老师说这周停课吗", True), ("Learn to Skate 下周有吗", True),
    ("明天学校有游泳课吗", False), ("明天有游泳课吗", False), ("今天有体育课吗", False), ("EXS 的 art class 周几", False),
    ("冰壶课这周有吗", False), ("明天天气怎么样", False)])
def test_is_course_question(q, course):
    # Red: extracurricular course not recognized (school-source gate would force Klasso / school lookup); or a school class /
    # swimming (school has it too) / unregistered course taken as extracurricular
    assert CF.is_course_question(q) is course


def test_unregistered_course_name_extracted_for_search():
    # Red: an unregistered course (curling) cannot be extracted, so it is missed even if in the calendar
    evs = [_ev("Mia 冰壶课", d, "10:00", "11:00", "u-curl") for d in _weekly(date(2026, 12, 12), date(2027, 1, 30))]
    res = run("冰壶课这周有吗", reader=Reader(evs))
    assert res["found"] and res["label"] == "冰壶课" and res["has_class"] is False and "2026-12-12" in res["answer_hint"]


# ---------------------------------------------------------------- which day is asked

@pytest.mark.parametrize("text,want", [
    ("这周日中午12:45", ("2026-12-06", "2026-12-06")), ("周日", ("2026-12-06", "2026-12-06")), ("下周六", ("2026-12-12", "2026-12-12")),
    ("上周三", ("2026-11-25", "2026-11-25")), ("明天", ("2026-12-06", "2026-12-06")), ("今天", ("2026-12-05", "2026-12-05")),
    ("1月10日", ("2027-01-10", "2027-01-10")), ("12月6号", ("2026-12-06", "2026-12-06")), ("2027-02-14", ("2027-02-14", "2027-02-14")),
    ("这周末", ("2026-12-05", "2026-12-06")), ("下周", ("2026-12-07", "2026-12-13")), ("这周", ("2026-11-30", "2026-12-06")),
    ("每周日几点", None), ("Learn to Skate L3-5 几点", None), ("滑冰课几点", None)])
def test_ask_span(text, want):
    # Red: "this Sunday" asked on Saturday resolves to next week; "every Sunday" treated as a day; "L3-5" as March 5; "Jan 10" across the year end as this January
    sp = CF.ask_span(text, ASKED)
    assert (None if sp is None else (sp[0].isoformat(), sp[1].isoformat())) == want


def test_date_param_overrides_and_bad_date_is_param_error():
    # Red: capability param date overridden by a day in the question; or an unrecognized date silently treated as "no day asked"
    res = run("滑冰课", when="2027-01-17")
    assert res["has_class"] is True and res["answer_hint"].startswith("有:") and "12:45" in res["answer_hint"]
    with pytest.raises(BeforeEffectError):
        run("滑冰课", when="下下下个月")


def test_no_date_lists_rule_and_next():
    # Red: with no day asked, says only "yes" without the pattern / next occurrence
    res = run("Mia 滑冰课在哪上")
    assert "date" not in res and "每周日 12:45–13:15" in res["answer_hint"] and "2027-01-10" in res["answer_hint"]


def test_in_progress_series_gives_prev_and_next():
    # Red: an ongoing series skipping the asked week is described as "not started / ended"
    res = run("2月13日有粤语课吗", today=date(2027, 2, 10))
    s = res["series"][0]
    assert res["has_class"] is False and s["prev"]["date"] == "2027-02-06" and s["next"]["date"] == "2027-02-20"
    assert "下一次 2027-02-20" in res["answer_hint"]


def test_community_course_means_mycity_series_only():
    # Red (real run): "when do community courses start" lists piano make-up / art / ballet and the 4-item cap pushes out the
    # 3 real MyCity community courses; or school days / After school are taken as courses
    res = run("社区课什么时候开始")
    titles = [s["title"] for s in res["series"]]
    assert titles == ["Mia Cantonese Fun for Preschoolers", "Mia 123, ABC's - Phonics and Math", "Mia Hip Hop"]
    assert res["label"] == "社区课" and "2027-01-09(周六)14:30 才开始" in res["answer_hint"]
    every = {s["title"] for s in run("Mia 都有哪些课外课")["series"]}
    assert {"画画课", "钢琴课", "到达芭蕾课", SKATE, "Mia Hip Hop"} <= every and not every & {"EXS", "After school", "到达教会"}


# ---------------------------------------------------------------- misses / other sources

def test_not_found_says_unsure_and_lists_every_source_never_asks_weekday():
    # Red: asks the family "tell me which weekday" before finishing the lookup; or does not say where it looked (calendar range, MyCity, mail)
    mail = Mail()
    res = run("这周日有冰球课吗", reader=Reader([]), mail=mail)
    hint = res["answer_hint"]
    assert res["found"] is False and hint.startswith("不确定") and "周几" not in hint
    assert "家庭日历 2026-08-07~2027-06-04" in hint and "MyCity 报名(本机还没有报名快照)" in hint and "邮件(近 365 天没搜到)" in hint
    assert mail.calls and [s["name"] for s in res["sources"]] == ["家庭日历", "MyCity 报名", "邮件(Gmail)"]
    assert CF.check_reply("不知道,你告诉我冰球课是周几", res) == "no_sources" and CF.check_reply(hint, res) == ""


def test_mail_searched_only_when_calendar_and_mycity_miss():
    # Red: connects to Gmail despite a calendar hit; or does not search mail when nothing else matched
    mail = Mail([{"date": "Tue, 01 Dec 2026 10:00:00 -0800", "subject": "Your Learn to Skate registration", "from": "Example City Oval"}])
    hit = run(ORIGINAL[0], mail=mail)
    assert not mail.calls and hit["sources"][-1]["status"] == "not_needed"
    miss = run("这周日还有滑冰课吗", reader=Reader([]), mail=mail)
    assert mail.calls and "Your Learn to Skate registration" in miss["answer_hint"] and "没进日历" in miss["answer_hint"]
    assert "Learn to Skate" in mail.calls[0][0]


def test_mail_body_mention_or_bulk_mail_stays_unsure():
    # Red (real run, hockey): Gmail hits a skating newsletter that mentions hockey in the body and a bulk promo mail,
    # answered as "there is a related mail... not in the calendar"
    mail = Mail([{"date": "Wed, 27 May 2026 09:00:00 -0700", "subject": "A little hockey for your wallet", "from": "Esso", "bulk": True},
                 {"date": "Sun, 20 Sep 2026 09:00:00 -0700", "subject": "Example City Oval Learn to Skate", "from": "Tyler Barn"}])
    res = run("这周日有冰球课吗", reader=Reader([]), mail=mail)
    hint = res["answer_hint"]
    assert res["found"] is False and hint.startswith("不确定") and "2 封提到,但都不像这门课的报名 / 上课信" in hint and "邮件(近 365 天搜了)" in hint
    reg = Mail([{"date": "Tue, 01 Dec 2026", "subject": "Hockey lessons registration confirmed", "from": "Example City Minor Hockey", "bulk": False}])
    assert "邮件里有相关的" in run("这周日有冰球课吗", reader=Reader([]), mail=reg)["answer_hint"]


def _snapshot(path, *, uid="gideon-myr-00599999-aaaa-v0"):
    path.write_text(json.dumps({"login": {"ok_at": datetime(2026, 12, 6, 8, 0, tzinfo=home_tz()).timestamp()}, "cal": {
        "00599999": {"title": "Mia Skating Lessons", "uid": uid, "course": {"name": "PRESCHOOL SKATING", "sessions": [
            ["2027-01-16", "10:00", "10:45", "Civic Arenas", "7551 Civic Gate", "Rink 1"],
            ["2027-01-23", "10:00", "10:45", "Civic Arenas", "7551 Civic Gate", "Rink 1"], "坏行"]}}}}), encoding="utf-8")
    return path


def test_mycity_snapshot_is_a_source_and_not_double_counted(tmp_path):
    # Red: a course registered in MyCity but not yet in the calendar is missed; or the same course already in the calendar counts twice
    snap = CF.load_mycity(_snapshot(tmp_path / "state.json"))
    assert snap["status"] == "ok" and snap["as_of"] == "2026-12-06 08:00" and len(snap["courses"][0]["sessions"]) == 2
    res = run("下周六有没有滑冰课", reader=Reader([]), myr=lambda: snap)
    by = {s["title"]: s for s in res["series"]}
    assert by["Mia Skating Lessons"]["source"] == "MyCity 报名" and "还没进家庭日历" in res["answer_hint"]
    assert res["sources"][1]["not_in_calendar"] == 1
    in_cal = CF.load_mycity(_snapshot(tmp_path / "s2.json", uid="gideon-cal-mia-skate-20270110"))
    res2 = run(ORIGINAL[0], myr=lambda: in_cal)
    assert [s["title"] for s in res2["series"]] == [SKATE] and res2["sources"][1]["not_in_calendar"] == 0


def test_load_mycity_missing_or_broken(tmp_path):
    # Red: no snapshot / broken snapshot fails the whole lookup (MyCity is a supplementary source)
    assert CF.load_mycity(tmp_path / "none.json")["status"] == "none"
    (tmp_path / "bad.json").write_text("{not json", encoding="utf-8")
    assert CF.load_mycity(tmp_path / "bad.json")["status"] == "unreadable"
    res = run("这周日有冰壶课吗", reader=Reader([]), myr=lambda: CF.load_mycity(tmp_path / "bad.json"))
    assert "快照读不了" in res["answer_hint"]


def test_calendar_unreadable_is_failed_not_no_class():
    # Red: unreadable calendar answered as "no such course" (a failed read must be failed, never pretend there is no class)
    with pytest.raises(ConnectionError):
        run(ORIGINAL[0], reader=Reader(boom=ConnectionError("HA down")))


def test_query_without_course_name_is_param_error():
    # Red: a long sentence with no course name is searched as a course name and answered "no such course"
    with pytest.raises(BeforeEffectError):
        run("你好,帮我看看这周末 Mia 都要去哪里玩一下吧好不好")


# ---------------------------------------------------------------- Gmail (read-only)

class FakeImap:
    def __init__(self, uids=b"11 12", fail_select=False):
        self.uids, self.fail_select, self.cmds = uids, fail_select, []

    def select(self, box, readonly=False):
        self.cmds.append(("select", box, readonly))
        return ("NO" if self.fail_select else "OK"), [b"1"]

    def response(self, key):
        return key, [b"7"]

    def uid(self, cmd, *args):
        self.cmds.append(("uid", cmd) + args)
        if cmd == "SEARCH":
            return "OK", [self.uids]
        hdr = b"Subject: Learn to Skate registration\r\nFrom: Example City Oval <reg@cityoval.example>\r\nDate: Tue, 1 Dec 2026 10:00:00 -0800\r\n\r\n"
        return "OK", [(b"1 (X-GM-MSGID 99 BODY[HEADER.FIELDS (SUBJECT)] {10}", hdr), b")"]

    def logout(self):
        self.cmds.append(("logout",))


def test_gmail_search_is_readonly_english_terms_and_never_raises():
    # Red: not opened read-only / sends write commands like STORE; Chinese names put into IMAP commands; connect failure raises out of the lookup
    imap = FakeImap()
    out = CF.gmail_search(["滑冰", "skating", "Learn to Skate"], 365, connect=lambda: imap)
    assert out["status"] == "ok" and out["hits"][0]["subject"] == "Learn to Skate registration" and out["hits"][0]["from"] == "Example City Oval"
    assert ("select", '"[Gmail]/All Mail"', True) in imap.cmds and imap.cmds[-1] == ("logout",)
    search = next(c for c in imap.cmds if c[:2] == ("uid", "SEARCH"))
    assert search[3] == "X-GM-RAW" and "skating" in search[4] and "newer_than:365d" in search[4] and "滑冰" not in search[4]
    assert all(c[1] in ("SEARCH", "FETCH") for c in imap.cmds if c[0] == "uid")
    assert CF.gmail_search(["滑冰"], 365, connect=lambda: pytest.fail("中文课名不该连 Gmail"))["status"] == "skipped"
    assert CF.gmail_search(["skating"], 365, connect=lambda: FakeImap(fail_select=True))["status"] == "unreadable"

    def boom():
        raise OSError("no net")
    assert CF.gmail_search(["skating"], 365, connect=boom)["status"] == "unreadable"


def test_gmail_search_mail_failures_noted_but_code_bugs_raise():
    # Red: MAIL_ERRORS misses imapfetch MailError (RuntimeError) / IMAP protocol errors, so a refused login fails the lookup;
    # a logout disconnect drops results already fetched; or falls back to except Exception and swallows code bugs (AttributeError) as "mail unreadable"
    class Refused(RuntimeError):
        pass

    def refused():
        raise Refused("Gmail IMAP 登录被拒")
    assert CF.gmail_search(["skating"], 365, connect=refused) == {"status": "unreadable", "why": "Refused", "hits": []}

    class ProtoErr(FakeImap):
        def uid(self, cmd, *args):
            raise CF.imaplib.IMAP4.error("BAD command")
    assert CF.gmail_search(["skating"], 365, connect=ProtoErr)["status"] == "unreadable"

    class DropOnLogout(FakeImap):
        def logout(self):
            raise CF.imaplib.IMAP4.abort("socket closed")
    out = CF.gmail_search(["skating"], 365, connect=DropOnLogout)
    assert out["status"] == "ok" and out["hits"][0]["subject"] == "Learn to Skate registration"

    class Buggy(FakeImap):
        def uid(self, cmd, *args):
            raise AttributeError("typo in our code")
    with pytest.raises(AttributeError):
        CF.gmail_search(["skating"], 365, connect=Buggy)


# ---------------------------------------------------------------- capability handler

def _raw(e):
    return {"summary": e["summary"], "start": {"dateTime": e["start"]}, "end": {"dateTime": e["end"]}, "location": e["location"],
            "description": e["description"], "uid": e["uid"], "recurrence_id": e["recurrence_id"]}


def test_capability_reads_wide_window_via_ha_without_calendar_events_cap(monkeypatch):
    # Red: handler goes through calendar.events (62-day cap / agent diagnosis); window not by home-zone local day; or reads real MyCity / Gmail
    monkeypatch.setattr(CF, "load_mycity", lambda p: {"status": "none", "courses": []})
    monkeypatch.setattr(CF, "gmail_search", lambda *a, **k: pytest.fail("命中了不该搜邮件"))
    seen = []
    ctx = Ctx(fake_run({"events": [_raw(e) for e in family_calendar() if "滑冰" in e["summary"]]}, seen),
              now=lambda: datetime(2026, 12, 5, 20, 11, tzinfo=home_tz()))
    res = CF.course_find({"query": ORIGINAL[0]}, ctx)
    assert res["found"] and res["has_class"] is False and res["series"][0]["first"] == "2027-01-10"
    p = payload_of(seen[0][0])
    assert p["op"] == "calendar" and p["entity_id"] == "calendar.jia_ting_chu_xing_2"
    assert p["start"].startswith("2026-08-07T00:00:00") and p["end"].startswith("2027-06-05T00:00:00")      # inclusive end 06-04 -> next day 00:00
    with pytest.raises(BeforeEffectError):
        CF.course_find({"query": " "}, ctx)


# ---------------------------------------------------------------- review regressions (1)

def test_mail_only_searched_when_alex_asks():
    # Red: when the spouse asks about a course, code searches the owner's whole Gmail with self-chosen English words (gmail.read_thread is owner-only)
    mail = Mail([{"date": "Tue, 01 Dec 2026", "subject": "Hockey lessons registration confirmed", "from": "Example City Minor Hockey"}])
    res = run("这周日有冰球课吗", reader=Reader([]), mail=mail, owner=False)
    assert not mail.calls and res["sources"][-1]["status"] == "owner_only"
    assert "Alex 的邮箱只在他问时搜,这次没搜" in res["answer_hint"] and "Hockey lessons" not in res["answer_hint"]
    assert run("这周日有冰球课吗", reader=Reader([]), mail=mail, owner=True)["sources"][-1]["status"] == "ok" and mail.calls


class ActorCtx(Ctx):
    def __init__(self, *a, actor=None, **k):
        super().__init__(*a, **k)
        self.actor = actor


@pytest.mark.parametrize("actor,searched", [("sam", False), ("alex", True), (None, False)])
def test_capability_gates_mail_by_actor(monkeypatch, actor, searched):
    # Red: handler ignores ctx.actor and searches the owner's Gmail whoever asks
    monkeypatch.setattr(CF, "load_mycity", lambda p: {"status": "none", "courses": []})
    calls = []
    monkeypatch.setattr(CF, "gmail_search", lambda *a, **k: calls.append(a) or {"status": "ok", "hits": []})
    ctx = ActorCtx(fake_run({"events": []}, []), now=lambda: datetime(2026, 12, 5, 20, 11, tzinfo=home_tz()), actor=actor)
    res = CF.course_find({"query": "这周日有冰球课吗"}, ctx)
    assert bool(calls) is searched and res["found"] is False


def test_next_skips_todays_class_that_already_started():
    # Red: compares only dates, so asked "when is ballet next" at 20:11 on Saturday, that morning's 11:40 class counts as "next"
    now = datetime(2026, 12, 5, 20, 11, tzinfo=home_tz())
    s = run("芭蕾下次什么时候", now=now)["series"][0]
    assert s["prev"]["date"] == "2026-12-05" and s["next"]["date"] == "2026-12-12"
    morning = run("芭蕾下次什么时候", now=datetime(2026, 12, 5, 9, 0, tzinfo=home_tz()))["series"][0]
    assert morning["next"]["date"] == "2026-12-05"


def test_asked_time_that_does_not_match_says_actual_time():
    # Red: "ballet Saturday 10:00?" checks only the date and says "yes" without saying it is actually 11:40
    res = run("下周六上午10点有芭蕾课吗")
    assert res["has_class"] is True and res["asked_time"] == "10:00" and res["time_match"] is False
    assert "不是 10:00" in res["answer_hint"] and "11:40" in res["answer_hint"]
    ok = run("下周六11:40有芭蕾课吗")
    assert ok["time_match"] is True and "不是" not in ok["answer_hint"]
    assert "time_match" not in run("下周六有芭蕾课吗")


@pytest.mark.parametrize("text,want", [("中午12:45", "12:45"), ("下午3点半", "15:30"), ("3:45pm", "15:45"), ("晚上7点", "19:00"),
                                       ("上午10点", "10:00"), ("Learn to Skate L3-5", None), ("2027-01-10", None), ("滑冰课几点", None)])
def test_ask_time(text, want):
    assert CF.ask_time(text) == want


def test_single_or_irregular_series_not_called_weekly():
    # Red: a one-off / every-few-days course is also described as "every X"
    one = [_ev("Mia 冰壶课", date(2027, 1, 16), "10:00", "11:00", "u-one", "Example City Curling Club")]
    hint = run("冰壶课这周有吗", reader=Reader(one))["answer_hint"]
    assert "只有这一次" in hint and "每周" not in hint and "Example City Curling Club" in hint
    odd = [_ev("Mia 冰壶课", d, "10:00", "11:00", "u-odd") for d in (date(2027, 1, 16), date(2027, 1, 19), date(2027, 1, 30))]
    s = run("冰壶课这周有吗", reader=Reader(odd))
    assert s["series"][0]["weekly"] is False and "不定期,共 3 次" in s["answer_hint"] and "每周" not in s["answer_hint"]
    past = run("这周有冰壶课吗", reader=Reader([_ev("Mia 冰壶课", date(2026, 11, 21), "10:00", "11:00", "u-past")]))["answer_hint"]
    assert "只在 2026-11-21(周六)10:00 有过一次" in past and "每周" not in past
    today_only = run("冰壶课在哪", today=date(2027, 1, 16), reader=Reader(one))["answer_hint"]
    assert "只有这一次" in today_only and "每周" not in today_only


def test_location_follows_the_occurrence_talked_about():
    # Red: the series changed venue midway, and "starts on" uses the last occurrence's location
    evs = [_ev("Mia 冰壶课", d, "10:00", "11:00", "u-move", "Example City Curling Club" if d < date(2027, 2, 1) else "Riverton Curling Club")
           for d in _weekly(date(2027, 1, 9), date(2027, 2, 20))]
    hint = run("这周有冰壶课吗", reader=Reader(evs))["answer_hint"]
    assert "Example City Curling Club" in hint and "Riverton Curling Club" not in hint


def test_mycity_only_answer_cites_mycity_not_family_calendar(tmp_path):
    # Red: a course only in the MyCity snapshot still ends with "据家庭日历" (per family calendar)
    snap = CF.load_mycity(_snapshot(tmp_path / "state.json"))
    hint = run("2027-01-16 有滑冰课吗", reader=Reader([]), myr=lambda: snap)["answer_hint"]
    assert hint.startswith("有:") and "据MyCity 报名" in hint and "据家庭日历" not in hint


def test_check_reply_catches_answers_that_contradict_the_calendar():
    # Red: with a class, "no class, usually 12:45" passes (because it has a time); without one, "有的" (yes) passes
    yes = run("滑冰课", when="2027-01-17")
    assert CF.check_reply("这周日没有滑冰课,平时是 12:45。", yes) == "contradict"
    assert CF.check_reply("有,2027-01-17 周日 12:45 在 Example City Oval。", yes) == ""
    no = run(ORIGINAL[0])
    assert CF.check_reply("有的,1月10日 12:45 那节。", no) == "contradict"
    assert "contradict" in CF.RETRY


def test_named_course_with_community_word_stays_narrow():
    # Red: "MyCity skating class" widens to all community courses because of "MyCity", letting Cantonese / Hip Hop in
    titles = {s["title"] for s in run("MyCity 的滑冰课什么时候开始")["series"]}
    assert titles == {SKATE}


@pytest.mark.parametrize("q,course", [("中文学校这周六有课吗", True), ("今天学校有钢琴课吗", False), ("上周末有滑冰课吗", True)])
def test_school_word_inside_course_name_is_not_school(q, course):
    # Red: the "school" (学校) inside "中文学校" (Chinese school, a course name) is taken as the question mentioning school
    assert CF.is_course_question(q) is course


def test_last_weekend_is_last_week():
    # Red: "last weekend" resolves to this weekend
    sp = CF.ask_span("上周末有滑冰课吗", ASKED)
    assert (sp[0].isoformat(), sp[1].isoformat()) == ("2026-11-28", "2026-11-29")


# ---------------------------------------------------------------- review regressions (2)

def _myr_snap(*courses):
    return {"status": "ok", "as_of": "2026-12-06 08:00", "courses": [
        {"title": t, "name": t.upper(), "uid": f"gideon-myr-{i}", "no": str(i),
         "sessions": [{"date": d, "start": "10:00", "end": "11:00", "location": "City Centre", "address": ""} for d in ds]}
        for i, (t, ds) in enumerate(courses)]}


def test_named_course_ignores_other_mycity_courses():
    # Red: "is there MyCity skating today" counts today's Cantonese class in the snapshot as "skating today"
    snap = _myr_snap(("Mia Cantonese", ["2026-12-05"]))
    res = run("MyCity 的滑冰课今天有吗", reader=Reader([]), myr=lambda: snap)
    assert res["found"] is False and not res["series"]
    assert run("今天有社区课吗", reader=Reader([]), myr=lambda: snap)["has_class"] is True      # generic community course still counts


def test_unrelated_mail_subjects_never_leave_the_mailbox():
    # Red: asked in a group chat, subjects / senders of private mail that only mention the course or are bulk mail end up in the reply / result
    mail = Mail([{"date": "Wed, 27 May 2026", "subject": "A little hockey for your wallet", "from": "Esso", "bulk": True},
                 {"date": "Sun, 20 Sep 2026", "subject": "Private: house offer", "from": "Realtor Joe"}])
    res = run("这周日有冰球课吗", reader=Reader([]), mail=mail)
    blob = json.dumps(res, ensure_ascii=False)
    assert "house offer" not in blob and "Realtor" not in blob and "A little hockey" not in blob
    assert res["mail_other"] == 2 and "2 封提到" in res["answer_hint"]


def test_relevant_mail_found_beyond_five_newest(monkeypatch):
    # Red: truncates to the latest 5 mails before filtering, so 5 newer bulk mails push out an in-range registration confirmation
    seen = {}

    def fake(terms, days, limit=5, connect=None):
        seen["limit"] = limit
        return {"status": "ok", "hits": [{"date": f"Mon, {d} Nov 2026", "subject": "Hockey Night deals", "from": "Esso", "bulk": True}
                                         for d in range(30, 24, -1)]
                + [{"date": "Tue, 01 Sep 2026", "subject": "Hockey lessons registration confirmed", "from": "Example City Minor Hockey"}]}
    monkeypatch.setattr(CF, "gmail_search", fake)
    res = CF.find("这周日有冰球课吗", read=Reader([]), today=ASKED, mycity=NO_MYR, owner=True)
    assert seen["limit"] > 5 and "Hockey lessons registration confirmed" in res["answer_hint"]
    assert "MyCity 报名(本机还没有报名快照)" in res["answer_hint"]      # must not always say "not in MyCity"


def test_school_scoped_query_is_param_error():
    # Red: calling course_find with "EXS swimming" / "school music class" answers a school class from extracurricular swimming in the family calendar
    for q in ("EXS swimming 周几", "今天学校音乐课几点"):
        with pytest.raises(BeforeEffectError):
            run(q)


def test_generic_question_skips_exs_english_class():
    # Red: for generic "extracurricular class", "EXS Music Class" counts as extracurricular because it contains "class"
    evs = family_calendar() + [_ev("EXS Music Class", date(2026, 12, 8), "09:00", "09:45", "u-exs-music")]
    titles = {s["title"] for s in run("Mia 都有哪些课外课", reader=Reader(evs))["series"]}
    assert "EXS Music Class" not in titles and "钢琴课" in titles


def test_arrival_reminder_time_is_not_class_start():
    # Red: "arrive at ballet 11:40" is an arrival time; "ballet at 12:15?" gets answered "not 12:15"
    noon = run("下周六中午12点15有芭蕾课吗")
    assert noon["asked_time"] == "12:15"
    assert noon["time_match"] is True and "不是" not in noon["answer_hint"]
    early = run("下周六上午10点有芭蕾课吗")
    assert early["time_match"] is False and "11:40 到场" in early["answer_hint"]


def test_check_reply_respects_asked_time_mismatch():
    # Red: when the class is at another time that day, "none at 10:00, ballet arrival 11:40" is judged wrong, while
    # "class at 10:00, also 11:40" passes
    res = run("下周六上午10点有芭蕾课吗")
    assert CF.check_reply("10:00 没有,那天芭蕾是 11:40 到场。", res) == ""
    assert CF.check_reply("10:00 有课,11:40 也有。", res) == "contradict"
    assert CF.check_reply("下周六有芭蕾课。", res) == "missed"
    assert CF.check_reply(res["answer_hint"], res) == ""


def test_every_other_week_is_not_weekly():
    # Red: a fixed biweekly course is described as "every Saturday"
    evs = [_ev("Mia 冰壶课", d, "10:00", "11:00", "u-biweekly") for d in (date(2027, 1, 9), date(2027, 1, 23), date(2027, 2, 6))]
    res = run("冰壶课这周有吗", reader=Reader(evs))
    assert res["series"][0]["weekly"] is False and "隔周六 10:00" in res["answer_hint"] and "每周" not in res["answer_hint"]


@pytest.mark.parametrize("text,want", [("1999-12-31", ("1999-12-31", "1999-12-31")), ("2027-02-30 有课吗", None),
                                       ("下周冰壶课几点", ("2026-12-07", "2026-12-13"))])
def test_ask_span_full_dates(text, want):
    # Red: only 20xx years recognized, so 1999-12-31 falls back to this year's 12-31; invalid 2027-02-30 falls back to "02-30"
    sp = CF.ask_span(text, ASKED)
    assert (None if sp is None else (sp[0].isoformat(), sp[1].isoformat())) == want


def test_far_date_reads_only_around_that_day():
    # Red: asking about a day in 2099 makes HA expand seventy-plus years of calendar at once
    reader = Reader([])
    run("滑冰课", when="2099-01-01", reader=reader)
    lo, hi = reader.calls[0]
    assert (hi - lo).days <= 400 and lo > date(2098, 1, 1)


def test_extract_keeps_course_after_next_week():
    # Red: "下周." (next week + any char) eats the first character of the course name: "下周冰壶课几点" (curling next week, what time) extracts "壶"
    assert CF.parse_question("下周冰壶课几点").label == "冰壶课"



# ---------------------------------------------------------------- review regressions (3)

def test_mail_searched_only_with_registered_course_names():
    # Red: an arbitrary model-supplied English word ("tax class") searches the owner's whole Gmail and private subjects reach the reply
    mail = Mail([{"date": "Tue, 01 Dec 2026", "subject": "Your tax return", "from": "CRA"}])
    for q in ("这周日有 tax class 吗", "这周日有冰壶课吗"):
        res = run(q, reader=Reader([]), mail=mail)
        assert res["sources"][-1]["status"] == "unregistered" and "没登记,没搜" in res["answer_hint"]
    assert not mail.calls
    run("这周日有冰球课吗", reader=Reader([]), mail=mail)
    assert mail.calls and set(mail.calls[0][0]) == {"冰球", "hockey"}


def test_cancelled_or_exs_entries_are_not_the_course():
    # Red: "skating class cancelled" counts as a class; "swimming class" treats "EXS Swimming Class" as extracurricular swimming
    evs = [_ev("Mia 滑冰课取消", date(2026, 12, 6), "12:45", "13:15", "u-cxl"),
           _ev("EXS Swimming Class", date(2026, 12, 7), "09:00", "10:00", "u-exs-swim")]
    assert run("这周日有滑冰课吗", reader=Reader(evs))["found"] is False
    assert run("下周一有游泳课吗", reader=Reader(evs))["found"] is False


def test_all_day_entry_does_not_confirm_asked_time():
    # Red: one all-day "skating class" entry affirms "class at 12:45"
    evs = [{**_ev("Mia 滑冰课", date(2026, 12, 6), "00:00", "00:00", "u-allday"), "start": "2026-12-06", "end": "2026-12-07", "all_day": True}]
    res = run("这周日中午12:45有滑冰课吗", reader=Reader(evs))
    assert res["has_class"] is True and "time_match" not in res


def test_matching_session_shown_even_past_four():
    # Red: only the 5th occurrence matches the asked time, but the reply lists the first 4 at other times
    evs = [_ev(f"Mia 冰壶课 {i}", date(2026, 12, 6), f"{8 + i:02d}:00", f"{8 + i:02d}:30", f"u-s{i}") for i in range(5)]
    res = run("这周日中午12点有冰壶课吗", reader=Reader(evs))
    assert res["time_match"] is True and "12:00" in res["answer_hint"]


def test_mixed_14_and_21_day_gaps_are_irregular():
    # Red: mixed 14- and 21-day gaps described as "biweekly"
    evs = [_ev("Mia 冰壶课", d, "10:00", "11:00", "u-mix") for d in (date(2027, 1, 9), date(2027, 1, 23), date(2027, 2, 13))]
    s = run("冰壶课这周有吗", reader=Reader(evs))
    assert s["series"][0]["every_weeks"] == 0 and "隔周" not in s["answer_hint"] and "不定期" in s["answer_hint"]


def test_single_session_at_window_edge_not_asserted_only_once():
    # Red: reading only one occurrence at the window edge asserts "only this once"
    evs = [_ev("Mia 冰壶课", date(2027, 6, 1), "10:00", "11:00", "u-edge")]
    hint = run("这周有冰壶课吗", reader=Reader(evs))["answer_hint"]
    assert "之后可能还有" in hint and ",只有这一次" not in hint


def test_check_reply_rejects_wrong_date():
    # Red: found a class Jan 17 12:45, but a reply saying Jan 24 12:45 passes
    res = run("滑冰课", when="2027-01-17")
    assert CF.check_reply("有,1月24日 12:45 在 Oval。", res) == "missed"
    assert CF.check_reply("有,1月17日 12:45 在 Oval。", res) == ""


def test_mycity_session_without_time_dropped(tmp_path):
    # Red: snapshot rows missing a start time are treated as all-day classes
    p = tmp_path / "state.json"
    p.write_text(json.dumps({"cal": {"1": {"title": "Mia Skating", "uid": "gideon-myr-1", "course": {"name": "SKATING", "sessions": [
        ["2027-01-16", None, None, "Civic"], ["2027-01-23", "10:00", "10:45", "Civic"]]}}}}), encoding="utf-8")
    snap = CF.load_mycity(p)
    assert [s["date"] for s in snap["courses"][0]["sessions"]] == ["2027-01-23"]


def test_answer_first_and_series_capped():
    # Red: with a wide window hitting many series, series come before the conclusion and the model never receives answer_hint after gateway truncation
    evs = [_ev(f"Mia 课{i} lesson", date(2027, 1, 4) + timedelta(days=i), "10:00", "11:00", f"u-many{i}") for i in range(12)]
    res = run("Mia 都有哪些课外课", reader=Reader(evs))
    assert list(res)[0] == "answer_hint" and len(res["series"]) == CF.SERIES_OUT and res["series_total"] == 12
