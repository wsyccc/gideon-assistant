# -*- coding: utf-8 -*-
"""gmail.course_notices: code searches, reads and classifies course providers' closure / holiday notices. Fake IMAP, ⛔ no network.
Invented mails: sent by the class platform classportal.example and by admin@exampledance.example itself; only Thanksgiving / fall break notices."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from gideon.connectors import course_find as CF
from gideon.connectors import course_notices as CN
from gideon.connectors import gmail as G
from gideon.core.executor import BeforeEffectError
from tests import test_gmail_find as TF

NOW = datetime(2026, 12, 16, 11, 24, tzinfo=ZoneInfo("America/Vancouver"))
# Chinese by design: course names, hints and refusals are family-facing.
EDC = "The Example Dance Centre"
PLATFORM = f"{EDC} <noreply@classportal.example>"
OWN = f"{EDC} <admin@exampledance.example>"

THANKS = TF.mail(PLATFORM, G.USER, "Thanksgiving weekend - studio closed", "<thanks@edc>",
                 "Hi families. There are no classes October 10-12 for Thanksgiving. Classes resume October 13.",
                 date="Thu, 01 Oct 2026 10:00:00 -0700")
FALL = TF.mail(PLATFORM, G.USER, "Fall Break", "<fall@edc>",
               "The studio is closed November 10-13 for fall break. See you next week! "
               "We are collecting donations for the Christmas hamper.", date="Mon, 02 Nov 2026 10:00:00 -0800")
FEEDBACK = TF.mail(OWN, G.USER, "Parent feedback survey", "<fb@edc>", "We would love your feedback.",
                   date="Mon, 14 Dec 2026 09:00:00 -0800")
OTHER = TF.mail("Some Other Studio <noreply@classportal.example>", G.USER, "Winter break at other studio", "<other@x>",
                f"No classes over winter break. Not {EDC}.", date="Tue, 15 Dec 2026 09:00:00 -0800")
SPOOF = TF.mail(f"{EDC} <noreply@evil.example>", G.USER, "Winter break", "<spoof@x>",
                "No classes over winter break. classportal.example", date="Tue, 15 Dec 2026 09:00:00 -0800")
XMAS = TF.mail(OWN, G.USER, "Holiday schedule", "<xmas@edc>",
               "The studio is closed December 21 to January 3 for winter break.\nFri | CLOSED, by appointment only",
               date="Tue, 15 Dec 2026 12:00:00 -0800")


class Ctx:
    def __init__(self, actor="alex"):
        self.actor = actor

    def now(self):
        return NOW


def box(monkeypatch, tmp_path, *mails):
    """Fake mailbox: X-GM-RAW from:(a OR b) is matched against the sender line."""
    w = TF.use(monkeypatch, tmp_path, TF.World(mails))

    def search(c, key, value):
        assert key == "X-GM-RAW"
        w.queries.append(value)
        domains = value.split("from:(", 1)[1].split(")", 1)[0].split(" OR ")
        return sorted(u for u, raw in w.boxes[c.box].items()
                      if any(d in raw.split(b"From:", 1)[1].split(b"\r\n", 1)[0].decode() for d in domains))
    monkeypatch.setattr(G, "_search", search)
    return w


def test_replay_only_thanksgiving_and_fall_break(monkeypatch, tmp_path):
    # Red check: matching the platform domain only, not the display name → another studio's winter notice counts; display name only → a spoofed mail counts
    w = box(monkeypatch, tmp_path, THANKS, FALL, FEEDBACK, OTHER, SPOOF)
    r = CN.notices({"course": "芭蕾"}, Ctx())
    assert r["matched"] == 3 and r["complete"] and not r["winter_notice"]
    assert [n["date"] for n in r["notices"]] == ["2026-11-02", "2026-10-01"]
    assert [n["topics"] for n in r["notices"]] == [["fall"], ["thanksgiving"]]
    assert "没有圣诞 / 寒假的停课通知" in r["hint"] and "感恩节(2026-10-01 发)" in r["hint"] and "秋假(2026-11-02 发)" in r["hint"]
    assert any("Christmas hamper" in m for m in r["mentions_winter"])      # Christmas mentioned without a closure: listed separately, ⛔ not a notice
    assert "exampledance.example" in w.queries[0] and "newer_than:120d" in w.queries[0]


def test_winter_notice_is_quoted(monkeypatch, tmp_path):
    # Red check: the winter closure sentence not classed as winter → answers "no Christmas notice"
    box(monkeypatch, tmp_path, THANKS, XMAS)
    r = CN.notices({"course": "EDC"}, Ctx())
    assert r["winter_notice"] and "December 21 to January 3" in r["hint"] and "没有圣诞" not in r["hint"]
    # seen live: footer opening hours "Fri | CLOSED" taken as a closure notice, one per mail
    assert not any("appointment" in s for n in r["notices"] for s in n["lines"]) and "break。" in r["hint"]
    assert CN.classify("Lost and found", "Fri | CLOSED, by appointment only")["lines"] == []
    assert CN.classify("Fall", "Tuesday, November 10: NO CLASSES - Admin Hours 11 AM-5 PM")["lines"]


def test_incomplete_scan_does_not_claim_there_is_none(monkeypatch, tmp_path):
    # Red check: says "no Christmas notice" although the scan limit was exceeded
    box(monkeypatch, tmp_path, THANKS, FALL, FEEDBACK)
    monkeypatch.setattr(CN, "MAX_SCAN", 1)
    r = CN.notices({"course": "ballet"}, Ctx())
    assert not r["complete"] and "不能说一定没有" in r["hint"]


def test_winter_notice_survives_truncation_and_negation_is_not_a_closure(monkeypatch, tmp_path):
    # Red check: winter notice past the truncation line → the hint cannot find it and raises StopIteration; "not closed" classed as a closure
    box(monkeypatch, tmp_path, XMAS, THANKS, FALL)
    monkeypatch.setattr(CN, "MAX_NOTICES", 1)
    r = CN.notices({"course": "EDC"}, Ctx())
    assert r["winter_notice"] and [n["topics"] for n in r["notices"]] == [["winter"]] and "December 21" in r["hint"]
    for s in ("We will not be closed on Dec 24.", "Classes won't be cancelled over winter break.", "圣诞期间照常上课,不停课。"):
        assert CN.classify("Hi", s)["lines"] == [], s


def test_camp_ads_and_abbreviated_dates():
    # Red check: a registration headline taken as a closure; splitting at "Dec." loses the date; a dateless headline quoted
    assert CN.classify("Winter Break Camp Registration Opens", "Sign up today.")["lines"] == []
    got = CN.classify("Winter Break", "No classes Dec. 24 to Jan. 3.")
    assert got["topics"] == ["winter"] and got["lines"][0] == "No classes Dec 24 to Jan 3."


def test_owner_only_and_unknown_course(monkeypatch, tmp_path):
    # Red check: identity check removed → Sam / the child read Alex's mailbox; an unknown course searches the whole mailbox
    w = box(monkeypatch, tmp_path, THANKS)
    with pytest.raises(BeforeEffectError, match="只给 Alex"):
        CN.notices({"course": "芭蕾"}, Ctx("sam"))
    with pytest.raises(BeforeEffectError, match="没登记"):
        CN.notices({"course": "钢琴"}, Ctx())
    assert w.queries == []


def test_course_keys_exist_in_course_find():
    # [[course_mail]].key is course_find's course key: a mismatch = the calendar half finds nothing
    assert CN.load_orgs() and {o.key for o in CN.load_orgs()} <= {g.key for g in CF.load().groups}
