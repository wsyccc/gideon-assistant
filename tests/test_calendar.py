# -*- coding: utf-8 -*-
"""Agent fallback for calendar.events: implausible read-back times (wall-clock drift within one recurring series) are
detected by a code rule; when the source is unreachable / unparseable, the agent adds a one-line diagnosis before the
error is re-raised (a failed read stays failed, never swallowed). Event titles / situations are Chinese by design.
Uses only fake ctx.run / injected fake judge; no real network."""
from __future__ import annotations

from datetime import date

import pytest

from gideon.connectors import calendar as CAL
from gideon.core.executor import BeforeEffectError
from tests.test_connectors import Ctx, fake_run


def ev(uid, summary, start, end, recurrence_id=""):
    d = {"uid": uid, "summary": summary, "start": {"dateTime": start}, "end": {"dateTime": end}}
    if recurrence_id:
        d["recurrence_id"] = recurrence_id
    return d


# ---------------------------------------------------------------- detect_time_drift (code rule)

def test_detect_time_drift_flags_same_uid_different_wall_clock():
    # Red if: one uid series reading back two wall-clock times (the "1 hour late from November" bug) is not flagged
    evs = [CAL.normalize_event(ev("u1", "钢琴课", "2026-10-17T17:15:00-07:00", "2026-10-17T18:00:00-07:00")),
           CAL.normalize_event(ev("u1", "钢琴课", "2026-11-07T18:15:00-08:00", "2026-11-07T19:00:00-08:00"))]
    out = CAL.detect_time_drift(evs)
    assert len(out) == 1 and out[0]["uid"] == "u1"
    assert sorted(out[0]["distinct_local_times"]) == ["17:15:00", "18:15:00"]


def test_detect_time_drift_ignores_consistent_series():
    # Red if: a normal series with a single wall-clock time is reported as drift
    evs = [CAL.normalize_event(ev("u1", "钢琴课", "2026-10-17T17:15:00-07:00", "2026-10-17T18:00:00-07:00")),
           CAL.normalize_event(ev("u1", "钢琴课", "2026-11-07T17:15:00-07:00", "2026-11-07T18:00:00-07:00"))]
    assert CAL.detect_time_drift(evs) == []


def test_detect_time_drift_ignores_explicit_reschedule_exceptions():
    # Red if: a legitimate rescheduled exception from move_occurrence (has recurrence_id) is reported as drift
    evs = [CAL.normalize_event(ev("u1", "钢琴课", "2026-10-17T17:15:00-07:00", "2026-10-17T18:00:00-07:00")),
           CAL.normalize_event(ev("u1", "钢琴课", "2026-11-07T19:00:00-08:00", "2026-11-07T19:45:00-08:00",
                                   recurrence_id="2026-11-07T17:15:00-07:00"))]
    assert CAL.detect_time_drift(evs) == []


def test_detect_time_drift_keeps_series_separate_by_uid():
    # Red if: series with different uids are compared together and contaminate each other
    evs = [CAL.normalize_event(ev("u1", "钢琴课", "2026-10-17T17:15:00-07:00", "2026-10-17T18:00:00-07:00")),
           CAL.normalize_event(ev("u2", "游泳课", "2026-10-18T18:15:00-07:00", "2026-10-18T19:00:00-07:00"))]
    assert CAL.detect_time_drift(evs) == []


def test_detect_time_drift_ignores_all_day_events():
    evs = [{**CAL.normalize_event({"uid": "u1", "summary": "Seattle", "start": {"date": "2026-10-18"},
                                    "end": {"date": "2026-10-20"}})}]
    assert CAL.detect_time_drift(evs) == []


# ---------------------------------------------------------------- events() wiring

def fake_now():
    from datetime import datetime, timezone
    return datetime(2026, 10, 20, 9, 0, tzinfo=timezone.utc).astimezone()


def test_events_reraises_same_type_with_agent_diagnosis_appended(monkeypatch):
    # Red if: an HA read failure is silently swallowed (no exception) or the exception type changes (failed-read
    # detection depends on the exception propagating)
    calls = []

    def fake_judge(**kw):
        calls.append(kw)
        return {"situation": kw["situation"], "judged": False,
                "verdict": "判不了:来源拉不到;已提醒 Alex", "label": "agent 三档全失败,如实未判",
                "attempts": "qwen:unavailable → codex:failed → claude:failed"}

    monkeypatch.setattr(CAL.CF, "judge", fake_judge)
    with pytest.raises(BeforeEffectError) as exc_info:
        CAL.events({"calendar": "family", "start": date(2026, 10, 17), "days": 3},
                   Ctx(lambda *a, **k: (255, "", "Connection refused"), now=fake_now))
    assert len(calls) == 1 and "拉不到" in calls[0]["situation"]
    assert "已提醒 Alex" in str(exc_info.value)   # the agent diagnosis is appended to the exception message for the owner


def test_events_malformed_event_during_normalize_also_hits_agent_diagnosis(monkeypatch):
    # Red if: normalize_event/sort sit outside the try, so parse errors from malformed events skip the agent
    # diagnosis, breaking the promise that calendar.events parse failures are covered by the fallback.
    calls = []

    def fake_judge(**kw):
        calls.append(kw)
        return {"situation": kw["situation"], "judged": True, "verdict": "某个事件缺开始时间",
                "label": "agent 判读+依据", "attempts": "codex:ok"}

    monkeypatch.setattr(CAL.CF, "judge", fake_judge)
    seen = []
    # normalize_event assumes the start field is a dict (HA's normal shape); a string here produces a real
    # parse-time AttributeError, proving it also reaches the agent diagnosis (not only transport failures of ha.call).
    reply = {"events": [{"summary": "bad event", "start": "not-a-dict"}]}
    with pytest.raises(Exception) as exc_info:   # noqa: PT011 -- exact type depends on normalize_event; we only care that diagnosis ran
        CAL.events({"calendar": "family", "start": date(2026, 10, 17), "days": 3}, Ctx(fake_run(reply, seen)))
    assert len(calls) == 1 and "解析失败" in calls[0]["situation"]
    assert "agent 判读+依据" in str(exc_info.value)


def test_events_reconstruction_falls_back_to_runtime_error_when_type_needs_more_args(monkeypatch):
    # Red if: when the exception class needs several constructor args, type(e)(diagnosis) raises TypeError and
    # masks the real read failure; it must fall back to RuntimeError instead of a new, more confusing exception.
    class NeedsTwoArgs(Exception):
        def __init__(self, a, b):
            super().__init__(a, b)
            self.a, self.b = a, b

    def fake_judge(**kw):
        return {"situation": kw["situation"], "judged": False, "verdict": "判不了",
                "label": "agent 三档全失败,如实未判", "attempts": "x"}

    def boom(*a, **k):
        raise NeedsTwoArgs("x", "y")

    monkeypatch.setattr(CAL.CF, "judge", fake_judge)
    with pytest.raises(RuntimeError) as exc_info:
        CAL.events({"calendar": "family", "start": date(2026, 10, 17), "days": 3}, Ctx(boom, now=fake_now))
    assert "判不了" in str(exc_info.value)


def test_events_fallback_situation_is_stable_across_varying_error_text(monkeypatch):
    # Red if: situation includes the raw exception text. Connection details vary during an ongoing outage, so a
    # changing situation defeats judge()'s "same situation, one push per day" dedupe and a single HA outage
    # pushes Bark repeatedly. situation must only distinguish calendar / exception type, not volatile message text.
    calls = []

    def fake_judge(**kw):
        calls.append(kw)
        return {"situation": kw["situation"], "judged": False, "verdict": "判不了", "label": "x", "attempts": "x"}

    monkeypatch.setattr(CAL.CF, "judge", fake_judge)
    with pytest.raises(BeforeEffectError):
        CAL.events({"calendar": "family", "start": date(2026, 10, 17), "days": 3},
                   Ctx(lambda *a, **k: (255, "", "Connection refused (attempt 1, 8s)"), now=fake_now))
    with pytest.raises(BeforeEffectError):
        CAL.events({"calendar": "family", "start": date(2026, 10, 17), "days": 3},
                   Ctx(lambda *a, **k: (255, "", "Connection refused (attempt 2, 11s, retrying)"), now=fake_now))
    assert len(calls) == 2 and calls[0]["situation"] == calls[1]["situation"]


def test_events_success_path_unaffected_by_fallback_wiring():
    # Red if: wiring in the fallback changes the shape of the normal read path (fields, ordering)
    seen = []
    reply = {"events": [
        {"summary": "接 Mia 放学", "start": {"dateTime": "2026-10-19T14:30:00-07:00"},
         "end": {"dateTime": "2026-10-19T15:00:00-07:00"}, "description": "安排：学校接人\n其它"},
        {"summary": "Seattle", "start": {"date": "2026-10-18"}, "end": {"date": "2026-10-20"}}]}
    out = CAL.events({"calendar": "family", "start": date(2026, 10, 17), "days": 3}, Ctx(fake_run(reply, seen)))
    assert out["count"] == 2 and "fallback" not in out and "time_drift" not in out


def test_events_attaches_fallback_when_drift_detected(monkeypatch):
    # Red if: implausible read-back time (drift) does not trigger the agent fallback, or the normal data is broken
    calls = []

    def fake_judge(**kw):
        calls.append(kw)
        return {"situation": kw["situation"], "judged": True, "verdict": "可能是时区规则变了",
                "label": "agent 判读+依据", "attempts": "codex:ok"}

    monkeypatch.setattr(CAL.CF, "judge", fake_judge)
    seen = []
    reply = {"events": [
        {"uid": "u1", "summary": "钢琴课", "start": {"dateTime": "2026-10-17T17:15:00-07:00"},
         "end": {"dateTime": "2026-10-17T18:00:00-07:00"}},
        {"uid": "u1", "summary": "钢琴课", "start": {"dateTime": "2026-11-07T18:15:00-08:00"},
         "end": {"dateTime": "2026-11-07T19:00:00-08:00"}}]}
    out = CAL.events({"calendar": "family", "start": date(2026, 10, 17), "days": 30}, Ctx(fake_run(reply, seen)))
    assert out["count"] == 2
    assert len(calls) == 1 and "不合理" in calls[0]["situation"]
    assert out["fallback"]["judged"] is True and out["time_drift"][0]["uid"] == "u1"
