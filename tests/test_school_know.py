# -*- coding: utf-8 -*-
"""School questions that find their own answer: on-the-spot image transcription written back to the cache /
family-confirmed facts across threads / weekly routine by weekday + school calendar / say where we looked when nothing
is found. DB = disposable pgdb PG; model, image fetch, transcription, calendar and embeddings are all fakes (sealed).
Chinese strings below are family-language inputs / outputs under test."""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from gideon.connectors import school_cache as SC
from gideon.connectors import school_know as K
from gideon.connectors._remote import RemoteOutcomeUnknown
from gideon.dev import backlogdb as BD
from gideon.gateway import convomem as CM

CONF = {"klass": "K2", "alias": {"library": ["library", "图书馆"], "thinklab": ["thinklab"], "pe": ["pe", "体育"]}}
TODAY = date(2026, 11, 5)       # Thursday
IMG = "https://imaging.klasso.example/a/lib.jpg?sig=ONE"
LIB_TABLE = "Library | K1/K4 | 周四\nLibrary | K2/K3 | 周二\nThinkLab | K2/K3 | 周五"


@pytest.fixture
def env(pgdb):
    c, name = pgdb
    BD.migrate(c.pg("gideon_admin", name), execute=True)
    pg = c.pg("gideon_rw", name)
    return SimpleNamespace(cache=SC.Cache(pg, "gideon", None), rt=K.Routines(pg), mem=CM.Memory(pg, bot="elsa"), mem2=CM.Memory(pg, bot="elsa"))


def post(ext="msg.1", body="Library Information 2026-27 see attached", url=IMG, **kw):
    return {"source": "klasso", "ext_id": ext, "kind": "消息", "klass": "", "title": "Ms. Hughes", "body": body, "attachment_text": "",
            "image_caption": kw.pop("cap", ""), "url": url, "published_at": "", "published_day": "2026-09-21"}


def fake_ask(msgs):
    """Stub extraction model: a table transcription yields one JSON row per line; the family message
    "周二是 library day" (Tuesday is library day) yields one row."""
    txt = msgs[-1]["content"]
    if "Library | K2/K3" in txt:
        return json.dumps({"routines": [
            {"subject": "library", "weekday": "周四", "klass": "K1,K4"}, {"subject": "library", "weekday": "周二", "klass": "K2,K3"},
            {"subject": "thinklab", "weekday": "周五", "klass": "K2,K3"}], "facts": []})
    if "library day" in txt:
        return json.dumps({"routines": [{"subject": "Library", "weekday": "星期二", "klass": "", "note": ""}], "facts": []})
    return "{}"


class Counter:
    def __init__(self):
        self.fetch = self.trans = 0

    def fetch_images(self, urls):
        self.fetch += 1
        return [Path("/tmp/x.jpg")]

    def transcribe(self, paths, ctx=""):
        self.trans += 1
        return LIB_TABLE


def status(open_=True, basis=()):
    return lambda p, ctx: {"open": open_, "basis": list(basis), "weekend": False}


def test_image_transcribed_once_and_written_back(env):
    # Regression: matched post with images not transcribed; or transcription not written back, so a second query refetched
    env.cache.put_many([post()])
    c = Counter()
    rows = env.cache.search("library")
    got = K.enrich_rows(rows, cache=env.cache, fetch_images=c.fetch_images, transcribe=c.transcribe)
    assert got["transcribed"] == ["msg.1"] and rows[0]["image_caption"] == LIB_TABLE and (c.fetch, c.trans) == (1, 1)
    rows2 = env.cache.search("library")
    assert "Library | K2/K3" in rows2[0]["image_caption"]                       # written back to the cache
    again = K.enrich_rows(rows2, cache=env.cache, fetch_images=c.fetch_images, transcribe=c.transcribe)
    assert again["transcribed"] == [] and (c.fetch, c.trans) == (1, 1)         # second query does not refetch


def test_signed_url_rotation_does_not_churn_versions_and_keeps_caption(env):
    # Regression: a new Klasso URL signature each round created a new version / the new version lost the caption
    env.cache.put_many([post()])
    assert env.cache.set_caption("klasso", "msg.1", LIB_TABLE)
    out = env.cache.put_many([post(url="https://imaging.klasso.example/a/lib.jpg?sig=TWO")])
    assert out["same"] == 1 and out["newver"] == 0
    cur = env.cache.full_row("klasso", "msg.1")
    assert cur["image_caption"] == LIB_TABLE and "sig=TWO" in cur["url"]       # same version refreshed to the latest signature; caption kept


def test_enrich_failure_reported_not_raised(env):
    # Regression: an image fetch failure raised and broke the query, or was silently swallowed
    env.cache.put_many([post()])
    rows = env.cache.search("library")
    got = K.enrich_rows(rows, cache=env.cache, fetch_images=lambda u: [], transcribe=lambda p, c="": "x")
    assert got["transcribed"] == [] and "images unavailable" in got["failed"][0]["reason"]
    assert env.cache.full_row("klasso", "msg.1")["image_caption"] == ""


def test_lookup_enriches_hit_with_image(env):
    # Regression: school.cache_search did not transcribe matched posts with images
    env.cache.put_many([post()])
    c = Counter()
    res = SC.lookup({"query": "library"}, cache=env.cache, enrich=lambda rows, ca: K.enrich_rows(rows, cache=ca, fetch_images=c.fetch_images, transcribe=c.transcribe))
    assert res["results"][0]["image_caption"] == LIB_TABLE and res["images"]["transcribed"] == ["msg.1"]


def test_routine_harvest_from_unprocessed_image_answers_tuesday(env):
    # Regression: empty routine table did not trigger search / transcription / extraction; or the answer was not K2's
    # Tuesday, lacked evidence, or omitted ThinkLab from the same image
    env.cache.put_many([post()])
    c = Counter()
    res = K.routine_query({"subject": "library day是周几"}, None, routines=env.rt, cache=env.cache, ask=fake_ask, day_status=status(), conf=CONF,
                          fetch_images=c.fetch_images, transcribe=c.transcribe, today=TODAY)
    assert res["found"] and res["weekdays"] == ["周二"] and res["by_class"]
    assert "Ms. Hughes" in res["evidence"][0]["evidence"] and res["related_subjects"] == ["thinklab"]
    assert any("transcribed images" in s for s in res["searched"])
    n = c.trans
    again = K.routine_query({"subject": "library"}, None, routines=env.rt, cache=env.cache, ask=fake_ask, conf=CONF, today=TODAY)
    assert again["weekdays"] == ["周二"] and c.trans == n                       # second query uses the routine table directly


@pytest.mark.parametrize("day,open_,basis,has", [
    ("today", True, [], False),                      # 11-05 is Thursday; K2 library is Tuesday -> no
    ("tomorrow", True, [], False),                   # Friday
    ("2026-11-10", True, [], True),                  # Tuesday -> yes
    ("2026-11-10", False, ["No School Nov 10"], False),   # Tuesday but closed per school calendar -> no
])
def test_routine_infers_weekday_and_closure(env, day, open_, basis, has):
    # Regression: keyword search only, no weekday derivation; or school closures ignored
    env.rt.add({"subject": "library", "weekday": 2, "klass": "K2,K3", "evidence": "klasso 消息「Ms. Hughes」", "evidence_ref": "klasso:m1"})
    res = K.routine_query({"subject": "library", "date": day}, None, routines=env.rt, day_status=status(open_, basis), conf=CONF, today=TODAY)
    assert res["has_class"] is has
    if basis:
        assert "No School" in res["answer_hint"]


def test_routine_not_found_lists_searched_and_asks_family(env):
    # Regression: when nothing is found, deflecting to "check Klasso" or not saying where we looked
    res = K.routine_query({"subject": "PE"}, None, routines=env.rt, cache=env.cache, ask=fake_ask, conf=CONF, today=TODAY)
    assert res["found"] is False and any("school content cache" in s for s in res["searched"]) and "ask directly" in res["instruction"]


SKATE_RES = {"ok": True, "extracurricular": True, "found": True, "has_class": False, "searched": ["家庭日历 2026-08-07~2027-06-04:查了,命中 11"],
             "answer_hint": "这周日(12月6日 周日)没有滑冰课:「Mia 滑冰课 Learn to Skate L3-5」2027-01-10(周日)12:45 才开始"}


class Course:
    """Fake family-calendar course lookup (course_find.find_for): records what was asked."""
    def __init__(self, res=None, boom=None):
        self.res, self.boom, self.calls = res, boom, []

    def __call__(self, subject, when):
        self.calls.append((subject, when))
        if self.boom:
            raise self.boom
        return self.res


def test_routine_extracurricular_subject_goes_to_family_calendar_not_school():
    # Regression: an extracurricular skating question was answered from the K2 school routine + calendar ("weekend, no
    # school, ask the family"). routines=None / exploding day_status: reaching the school path fails the test.
    course = Course(SKATE_RES)
    res = K.routine_query({"subject": "滑冰课", "date": "2026-12-06"}, None, routines=None, conf=CONF, today=TODAY,
                          day_status=lambda *a: pytest.fail("extracurricular class must not query the school calendar"), course=course)
    assert course.calls == [("滑冰课", "2026-12-06")] and res["found"] is True and res["extracurricular"] is True
    assert "2027-01-10" in res["answer_hint"] and "ask directly" not in res.get("instruction", "")
    assert res["results"] == []      # gateway treats results as high-priority school evidence; family-calendar classes must not count
    with pytest.raises(RuntimeError, match="calendar__course_find"):      # calendar unreadable: fail, never fall back to the school routine
        K.routine_query({"subject": "芭蕾"}, None, routines=None, conf=CONF, today=TODAY, course=Course(boom=ConnectionError("HA")))


def test_routine_unknown_subject_checks_family_calendar_before_asking_family(env):
    # Regression: a class missing from the routine (unregistered extracurricular) went straight to asking the family
    # without checking the family calendar; or school specialist classes (library / PE) used calendar entries
    course = Course({**SKATE_RES, "answer_hint": "冰壶课 12-12 才开始", "label": "冰壶课"})
    res = K.routine_query({"subject": "冰壶", "date": "today"}, None, routines=env.rt, conf=CONF, today=TODAY, course=course)
    assert course.calls == [("冰壶", TODAY.isoformat())] and res["found"] is True and res["note"] == K.COURSE_NOTE
    # Regression: raw "yesterday" passed to course_find (which does not parse it) -> misreported as unreadable calendar
    yday = Course(SKATE_RES)
    K.routine_query({"subject": "冰壶", "date": "yesterday"}, None, routines=env.rt, conf=CONF, today=TODAY, course=yday)
    assert yday.calls == [("冰壶", (TODAY - timedelta(days=1)).isoformat())]
    assert any("家庭日历" in s for s in res["searched"]) and any("weekly routine" in s for s in res["searched"])
    miss = Course({**SKATE_RES, "found": False, "searched": ["家庭日历 …:查了,命中 0", "MyCity 报名:没有快照,命中 0"]})
    res2 = K.routine_query({"subject": "冰壶"}, None, routines=env.rt, conf=CONF, today=TODAY, course=miss)
    assert res2["found"] is False and any("MyCity" in s for s in res2["searched"]) and "ask directly" in res2["instruction"]
    school = Course(SKATE_RES)
    assert K.routine_query({"subject": "PE"}, None, routines=env.rt, conf=CONF, today=TODAY, course=school)["found"] is False
    assert school.calls == []
    # Regression: in the fallback calendar lookup, HA unreachable (BeforeEffectError) failed the whole school query;
    # it must only be recorded and the family asked as usual
    down = Course(boom=K.BeforeEffectError("HA unreachable"))
    res3 = K.routine_query({"subject": "冰壶"}, None, routines=env.rt, conf=CONF, today=TODAY, course=down)
    assert res3["found"] is False and any("read failed" in s and "HA unreachable" in s for s in res3["searched"])
    # Regression: CALENDAR_ERRORS missed RemoteOutcomeUnknown (RuntimeError) / network down (OSError) / HA reply without
    # events (KeyError) -> no school answer; or a bare except Exception swallowed code bugs (AttributeError) as unreadable
    for err in (RemoteOutcomeUnknown("remote unknown"), ConnectionError("HA"), KeyError("events"), ValueError("bad time")):
        got = K.routine_query({"subject": "冰壶"}, None, routines=env.rt, conf=CONF, today=TODAY, course=Course(boom=err))
        assert got["found"] is False and any("read failed" in s and type(err).__name__ in s for s in got["searched"])
    with pytest.raises(AttributeError):
        K.routine_query({"subject": "冰壶"}, None, routines=env.rt, conf=CONF, today=TODAY, course=Course(boom=AttributeError("bug")))
    # Regression: an explicit EXS swimming question missing from the routine was answered with a family-calendar class
    exs = Course({**SKATE_RES, "label": "游泳课"})
    assert K.routine_query({"subject": "EXS swimming"}, None, routines=env.rt, conf=CONF, today=TODAY, course=exs)["found"] is False
    assert exs.calls == []


def test_family_fact_crosses_topics_and_beats_notice(env):
    # Regression: a fact stated in thread A was not found in thread B; or source / date missing
    got = K.learn_from_message("周二是 library day", "Alex", fake_ask, routines=env.rt, mem=env.mem, thread="topicA", today=date(2026, 11, 3), conf=CONF)
    assert got["routines"] == 1 and got["facts"] >= 1
    block = CM.build_block(env.mem2, "topicB", "library day是周几", [])
    assert "周二" in block and "Alex 11-3" in block                              # thread B's prompt carries the cross-thread fact (who confirmed, when)
    res = K.routine_query({"subject": "library"}, None, routines=env.rt, conf=CONF, today=TODAY)
    assert res["weekdays"] == ["周二"] and res["evidence"][0]["confirmed_by"] == "Alex"


def test_family_confirmation_overrides_notice_with_conflict_flag(env):
    # Regression: announcement vs family confirmation conflict silently resolved
    env.rt.add({"subject": "library", "weekday": 4, "klass": "K2", "evidence": "公告", "evidence_ref": "klasso:m1"})
    env.rt.add({"subject": "library", "weekday": 2, "klass": "K2", "evidence": "Alex 11-3", "evidence_ref": "msg:1", "confirmed_by": "Alex"})
    res = K.routine_query({"subject": "library"}, None, routines=env.rt, conf=CONF, today=TODAY)
    assert res["weekdays"] == ["周二"] and "conflict" in res


def test_learn_gate_skips_unrelated_chat_and_bad_model_output(env):
    # Regression: small talk sent to the model; or invalid model output (bad weekday) stored
    called = []
    K.learn_from_message("今天天气不错", "Sam", lambda m: called.append(1) or "{}", routines=env.rt, mem=env.mem, conf=CONF)
    assert not called
    bad = lambda m: json.dumps({"routines": [{"subject": "library", "weekday": "星期九"}, {"subject": "", "weekday": "周二"}], "facts": []})  # noqa: E731
    assert K.learn_from_message("周二是 library day", "Sam", bad, routines=env.rt, mem=env.mem, conf=CONF) == {"routines": 0, "facts": 0}


def test_add_idempotent_and_void(env):
    # Regression: replay wrote duplicate rows; voided rows still returned
    r = {"subject": "pe", "weekday": 1, "klass": "K2", "evidence": "x", "evidence_ref": "r"}
    assert env.rt.add(r) is True and env.rt.add(r) is False
    assert env.rt.void([x["id"] for x in env.rt.find("pe")], "错") == 1 and env.rt.find("pe") == []


def test_parse_weekday_and_day_words():
    assert [K.parse_weekday(x) for x in ("周二", "星期日", "Tue", "thursday", "5", "周九", "")] == [2, 7, 2, 4, 5, None, None]
    assert K.resolve_day("明天", TODAY) == date(2026, 11, 6)


def test_capability_handler_refuses_without_db_in_tests():
    # Regression: the capability handler (school.routine) connected to the real DB in tests / file mode; must raise
    # BeforeEffectError cleanly
    from gideon.core.executor import BeforeEffectError
    with pytest.raises(BeforeEffectError):
        K.school_routine({"subject": "library"}, None)
