# -*- coding: utf-8 -*-
"""gmail-watch muting / weekly reminder. Preference texts and verdict fixtures are Chinese model input by design."""
from __future__ import annotations

from datetime import date, datetime

import pytest

from services.gmail_watch.test_watch import CONF, TODAY, Env, W, msg


# ---- mute list / preference muting / weekly reminder
WS = "noreply@broker.example"
CONF2 = {**CONF, "mute": {"domains": ["association.example"], "names": ["Newsy"], "addresses": []},
         "preference": [{"text": "ExampleBroker 每周二定投成功的成交确认不用推"}],
         "preference_exceptions": {"keywords": ["failed", "declined", "insufficient", "unsuccessful", "失败"]},
         "expect": [{"name": "ws", "domain": "broker.example", "weekday": 1, "remind_weekday": 2, "remind_hour": 7, "title": "没看到成交确认"}]}


def run2(e, p, now=None, today=TODAY):
    now = now or datetime(2026, 11, 5, 10, 0, tzinfo=W.TZ)      # fixed Thursday: now=None reads the real clock and the Wednesday 7:00 reminder could fire
    return W.run(now=now, connect=lambda: e.conn, classify=e.classify, web=e.web, push=e.push, alert_push=e.alert_push,
                 cal_write=e.cal_write, state_path=p, today=today, conf=CONF2)


def test_mute_list_skips_before_model_and_before_child(tmp_path):
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")})
    run2(e, p)
    e.conn.mails[2] = msg("<2@x>", frm="do-not-reply@association.example", subj="CBC")
    assert run2(e, p) == 0 and e.pushes == [] and e.prompts == [] and "<2@x>" in W.load_state(p)["seen"]


def test_weekly_confirmations_quiet_but_failures_pushed(tmp_path):
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, verdict={"verdict": "quiet", "reason": "例行"})
    run2(e, p)
    for i in range(2, 9):
        e.conn.mails[i] = msg(f"<{i}@x>", frm=WS, subj="order filled", text="ok")
    run2(e, p)
    run2(e, p)
    assert e.pushes == [] and len(e.prompts) == 7 and "Alex 的偏好(原话)" in e.prompts[0]
    e.conn.mails[20] = msg("<20@x>", frm=WS, subj="Recurring buy failed", text="Insufficient funds")
    run2(e, p)
    assert len(e.pushes) == 1
    e.verdict = {"verdict": "push"}
    e.conn.mails[21] = msg("<21@x>", frm=WS, subj="Account security alert", text="login")
    run2(e, p)
    assert len(e.pushes) == 2


def test_quiet_never_applies_to_child_sender(tmp_path):
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, verdict={"verdict": "quiet"})
    run2(e, p)
    e.conn.mails[2] = msg("<2@x>", frm="a@exampledance.example")
    run2(e, p)
    assert len(e.pushes) == 1 and e.pushes[0][3] == ["course"]      # Red if: a listed sender is swallowed by preference muting; exampledance is a course provider → courses group


def test_wednesday_reminder_only_without_tuesday_mail(tmp_path):
    tue, wed = date(2026, 11, 3), date(2026, 11, 4)
    now = datetime(2026, 11, 4, 8, 0, tzinfo=W.TZ)
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, verdict={"verdict": "quiet"})
    run2(e, p, today=tue)
    run2(e, p, now=datetime(2026, 11, 4, 6, 0, tzinfo=W.TZ), today=wed)
    assert e.pushes == []
    run2(e, p, now=now, today=wed)
    assert [x[0] for x in e.pushes] == ["没看到成交确认"]
    run2(e, p, now=now, today=wed)
    assert len(e.pushes) == 1
    p2 = tmp_path / "s2.json"
    e2 = Env({1: msg("<1@x>")}, verdict={"verdict": "quiet"})
    run2(e2, p2, today=tue)
    e2.conn.mails[2] = msg("<2@x>", frm=WS, subj="filled")
    run2(e2, p2, today=tue)
    run2(e2, p2, now=now, today=wed)
    assert e2.pushes == []


@pytest.mark.parametrize("group,want", [("school", ["group"]), (None, ["alex"])])
def test_quiet_never_applies_when_model_says_child_related(tmp_path, group, want):
    # Red if: mail the model calls child / school related from an unlisted sender, also judged quiet, is muted and the family group misses it;
    # child-related mail that is neither school nor course (Alex only) must also be pushed, not muted
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, verdict={"verdict": "quiet", "child_related": True, "child_group": group})
    run2(e, p)
    e.conn.mails[2] = msg("<2@x>", frm="info@somecamp.org")
    run2(e, p)
    assert len(e.pushes) == 1 and e.pushes[0][3] == want
