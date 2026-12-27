# -*- coding: utf-8 -*-
"""Activities that follow school (school-follow): series attached to EXS school days occur only on days the EXS series occur; the daily reconciliation maintains them + tells the EXS group;
when creating an event the school-follow decision subgraph decides whether to attach; existing series migrate via calendar.school_follow. School calendar / CalDAV / model are all fake."""
from __future__ import annotations

import importlib.util
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from gideon import config as C
from gideon.adapters import flowgraph as FG
from gideon.connectors import calendar_write as W
from gideon.connectors import ics as I
from gideon.connectors import school as S
from gideon.connectors import school_day as D
from gideon.connectors import school_follow as F
from gideon.connectors import school_keydates as KD
from gideon.core.executor import Executor
from gideon.core.store import Store
from tests.test_calendar_write import FakeCalDAV, write_caps_enabled

pytestmark = pytest.mark.usefixtures("fake_caldav_pw")

ROOT = Path(__file__).resolve().parents[1]
VAN = ZoneInfo("America/Vancouver")
TODAY = date(2026, 11, 10)                                    # a Tuesday; Wednesdays = 11-11 / 11-18 / 11-25 / 12-02 / 12-09 …
WW_UID = "gideon-fs-ww-test"
# school calendar snapshot: events run to 12-11 (coverage trusted up to there), 11-25 (Wed) is originally a school day
CONCERT = {"summary": "EC: Winter Concert", "start": "2026-12-10", "end": "2026-12-11", "description": "", "uid": "c@exampleschool.example"}
HERO = {"summary": "EC: Hero Day (dress up)", "start": "2026-11-13", "end": "2026-11-14", "description": "", "uid": "h@exampleschool.example"}
FAIR = {"summary": "EC: Book Fair", "start": "2026-11-23", "end": "2026-11-24", "description": "", "uid": "b@exampleschool.example"}
PJ = {"summary": "EC: Pajama Day", "start": "2026-12-03", "end": "2026-12-04", "description": "", "uid": "pj@exampleschool.example"}
PROD_WED = {"summary": "EC: K-5 Pro-D Day (No School)", "start": "2026-11-25", "end": "2026-11-26", "description": "",
            "uid": "pw@exampleschool.example"}


def ww_ics(first="20261111T104500", *, extra: str = "", uid=WW_UID, rrule="FREQ=WEEKLY;BYDAY=WE", mark=False) -> str:
    m = "X-GIDEON-FOLLOWS:exs\r\n" if mark else ""
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Alex//Gideon//ZH\r\nBEGIN:VEVENT\r\n"
            f"UID:{uid}\r\nDTSTART;TZID=America/Vancouver:{first}\r\nDTEND;TZID=America/Vancouver:{first[:9]}114500\r\n"
            f"RRULE:{rrule}\r\nSUMMARY:Nature Walk\r\nLOCATION:River Trail\r\nDESCRIPTION:(由 Gideon 创建)\r\n{m}{extra}"
            "SEQUENCE:3\r\nDTSTAMP:20261122T020257Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "America/Vancouver")
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path / "state"))
    fake = FakeCalDAV()
    fake.res = {}
    snap = {"events": [HERO, FAIR, PJ, CONCERT]}
    monkeypatch.setattr(S, "calendar_snapshot", lambda params, ctx: {"events": snap["events"]})
    monkeypatch.setattr(KD, "fetch_issues", lambda today, campus, cache=None: ([], []))
    clock = {"now": datetime(2026, 11, 10, 7, 15, tzinfo=VAN)}
    ex = Executor(C.load(write_caps_enabled(tmp_path)), Store(tmp_path / "g.db"), run=fake.run,
                  lock_dir=tmp_path / "l", now=lambda: clock["now"])
    return ex, fake, snap, clock


def go(ex, cap, params, rid):
    return ex.execute(cap, params, principal_kind="cli", principal_id="alex", request_id=rid)


def ww(fake) -> F.Follower:
    return F.parse(fake.res[W.href_for(WW_UID)][1], VAN)


def walk_days(fake, lo=TODAY, hi=date(2027, 6, 30)) -> list[date]:
    f = ww(fake)
    return [d for d in F.occurrences(f, hi, VAN) if d >= lo and d not in f.exdates]


def exs_days(fake, lo=TODAY) -> set[date]:
    return {d for k in ("exs-mth", "exs-fri")
            for d in D.state_from_ics(fake.res[W.href_for(f"gideon-schoolday-{k}-2026")][1], VAN).schedule(lo)}


# ---------------- decision subgraph school-follow ----------------

HOURS = {"MO": ["08:25", "14:40"], "TU": ["08:25", "14:40"], "WE": ["08:25", "14:40"], "TH": ["08:25", "14:40"],
         "FR": ["09:00", "14:45"]}
REQ = {"title": "Nature Walk", "days": ["WE"], "start": "10:45", "end": "11:45", "location": "River Trail",
       "notes": "", "source": "", "follows": "auto", "holiday_shift": True}


def _s(**kw) -> dict:
    return {"req": {**REQ, **kw}, "hours": HOURS, "target": "exs"}


def test_follow_graph_every_edge(monkeypatch):
    # Red if: routing changed / an edge missed (missing_edges non-empty) / school source not attached directly / model asked outside class hours too / no model answer without fallback
    monkeypatch.setattr(F, "judge_real", lambda req, t: True)
    paths = []
    for kw, want in [({"follows": "none"}, ""), ({"follows": "exs"}, "exs"), ({"start": "15:00", "end": "16:00"}, ""),
                     ({"days": ["SA"]}, ""), ({"source": "klasso"}, "exs")]:
        out, walk = FG.trace(F.APP, _s(**kw))
        assert out["verdict"] == want and walk == ["rules"], (kw, out, walk)
        paths.append(list(walk))
    out, walk = FG.trace(F.APP, _s())
    assert (out["verdict"], out["by"], list(walk)) == ("exs", "model", ["rules", "judge"])
    paths.append(list(walk))
    monkeypatch.setattr(F, "judge_real", lambda req, t: False)
    out, _w = FG.trace(F.APP, _s())
    assert (out["verdict"], out["by"]) == ("", "model")
    for bad in (lambda req, t: None, lambda req, t: (_ for _ in ()).throw(RuntimeError("qwen down"))):
        monkeypatch.setattr(F, "judge_real", bad)
        out, walk = FG.trace(F.APP, _s())
        assert (out["verdict"], out["by"], list(walk)) == ("exs", "fallback", ["rules", "judge", "fallback"])
    paths.append(list(walk))
    assert FG.missing_edges(F.APP, paths) == []
    assert FG.route(F.APP, "rules", {**_s(), "verdict": "ask"}) == "judge"
    assert FG.route(F.APP, "judge", {**_s(), "verdict": "ask"}) == "fallback"


def test_follow_graph_doc_matches():
    # Red if: the graph changed without updating the mermaid in docs/design/school-follow.md
    assert FG.doc_problem(F.APP, ROOT / "docs/design/school-follow.md", "school-follow") is None


def test_in_school_hours_needs_whole_slot_on_school_days():
    # Red if: only the start time is checked (14:30–15:30 across dismissal counts) / Friday judged by the Mon–Thu 08:25
    assert F.in_school_hours({"days": ["WE"], "start": "10:45", "end": "11:45"}, HOURS)
    assert not F.in_school_hours({"days": ["WE"], "start": "14:30", "end": "15:30"}, HOURS)
    assert not F.in_school_hours({"days": ["FR"], "start": "08:30", "end": "09:30"}, HOURS)
    assert not F.in_school_hours({"days": [], "start": "10:00", "end": "11:00"}, HOURS)


# ---------------- reconciliation pure functions ----------------

def test_plan_follows_exs_days_and_keeps_teacher_cancel():
    # Red if: a no-school Wednesday still occurs / a Wednesday EXS has not scheduled occurs / a teacher-cancelled occurrence (not in SKIP) is restored / no end at school year end / recompute still writes
    text = ww_ics(extra="EXDATE;TZID=America/Vancouver:20261118T104500\r\n", mark=True)   # teacher cancelled 11-18
    f = F.parse(text, VAN)
    exs = {date(2026, 11, 11), date(2026, 11, 18), date(2026, 12, 2), date(2026, 12, 9)}   # 11-25 closed; nothing scheduled after 12-09
    p = F.plan(f, text, exs, TODAY, date(2027, 6, 30), VAN, now=datetime(2026, 11, 10, tzinfo=timezone.utc))
    g = F.parse(p.text, VAN)
    assert sorted(set(F.occurrences(g, date(2027, 6, 30), VAN)) - g.exdates) == [date(2026, 11, 11), date(2026, 12, 2),
                                                                                  date(2026, 12, 9)]
    assert date(2026, 11, 18) in g.exdates and date(2026, 11, 18) not in g.skip
    assert date(2026, 11, 25) in g.skip and g.until == date(2027, 6, 30) and g.target == "exs"
    assert "River Trail" in p.text and "(由 Gideon 创建)" in p.text           # other fields unchanged
    assert F.plan(g, p.text, exs, TODAY, date(2027, 6, 30), VAN).text is None      # idempotent
    # 11-25 closure lifted (EXS restores it) → restored here too; the teacher-cancelled 11-18 still is not
    p2 = F.plan(g, p.text, exs | {date(2026, 11, 25)}, TODAY, date(2027, 6, 30), VAN)
    g2 = F.parse(p2.text, VAN)
    assert date(2026, 11, 25) not in g2.exdates and date(2026, 11, 18) in g2.exdates
    assert F.readback_problem(p2.text, p2.want, VAN) == ""
    assert "exdates" in F.readback_problem(p.text, p2.want, VAN)                   # a read-back mismatch is detectable


def test_plan_adopt_treats_old_holiday_exdates_as_skip_and_drops_shift_override():
    # Red if: migration takes the winter-break EXDATE excluded once at creation as a teacher cancellation (never restored if the break is lifted) / keeps the holiday-shift override moved to Thursday
    over = ("END:VEVENT\r\nBEGIN:VEVENT\r\nUID:" + WW_UID + "\r\nRECURRENCE-ID;TZID=America/Vancouver:20261125T104500\r\n"
            "DTSTART;TZID=America/Vancouver:20261126T104500\r\nDTEND;TZID=America/Vancouver:20261126T114500\r\nSUMMARY:Nature Walk\r\n")
    text = ww_ics(extra="EXDATE;TZID=America/Vancouver:20261216T104500\r\n" + over)
    f = F.parse(text, VAN, need_mark=False)
    assert f.overrides == {date(2026, 11, 25)}
    exs = {date(2026, 11, 11), date(2026, 11, 18), date(2026, 12, 2), date(2027, 1, 6)}   # 12-16 is within the scheduled school calendar, not a school day
    p = F.plan(f, text, exs, TODAY, date(2027, 6, 30), VAN, target="exs", adopt=True)
    g = F.parse(p.text, VAN)
    assert date(2026, 12, 16) in g.skip and not g.overrides and "20261126T104500" not in p.text
    assert sorted(set(p.before) - set(p.after))[:2] == [date(2026, 11, 25), date(2026, 12, 9)]


# ---------------- also maintained by calendar.school_day_sync + school-calendar-watch notification ----------------

def _load_watch():
    spec = importlib.util.spec_from_file_location("school_watch_for_follow", ROOT / "services/school_watch/watch.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_replay_fake_calendar_change_wednesday_closed_walk_gone_and_exs_group_told(env, tmp_path):
    # Red if (acceptance replay): a Wednesday turns into a closure but Nature Walk is still there / the EXS group gets nothing / the note does not mention Nature Walk;
    # any Wednesday without EXS has Nature Walk; a single teacher cancellation is restored by reconciliation
    ex, fake, snap, clock = env
    fake.res[W.href_for(WW_UID)] = ("w1", ww_ics(mark=True))
    watch = _load_watch()
    pushes = []

    def execute(cap, params, rid):
        return ex.execute(cap, params, principal_kind="cli", principal_id="alex", request_id=rid)

    def push(title, body, rid):
        pushes.append((title, body))
        return "succeeded"
    state = tmp_path / "sd.json"
    assert watch.school_days(execute, push, TODAY, path=state, get=ex.store.get, nonce="a") == 0
    # first creation is not announced day by day; only one line saying Nature Walk follows EXS up to the school year end (it had no UNTIL)
    assert len(pushes) == 1 and pushes[0][1] == "Nature Walk:跟着 EXS 上学日走,排到学年末 06-30 为止"
    pushes.clear()
    assert date(2026, 11, 25) in walk_days(fake) and set(walk_days(fake)) <= exs_days(fake)
    assert ww(fake).until == date(2027, 6, 30)
    # the teacher says no 12-02 (single cancellation)
    o = go(ex, "calendar.cancel_occurrence", {"uid": WW_UID, "occurrence": datetime(2026, 12, 2, 10, 45, tzinfo=VAN).isoformat()}, "cx-1")
    assert o.status == "succeeded", o.as_dict()
    # school calendar change: 11-25 (Wed) becomes a closure
    snap["events"] = [HERO, FAIR, PROD_WED, PJ, CONCERT]
    clock["now"] = datetime(2026, 11, 11, 7, 15, tzinfo=VAN)
    assert watch.school_days(execute, push, date(2026, 11, 11), path=state, get=ex.store.get, nonce="b") == 0
    assert date(2026, 11, 25) not in walk_days(fake) and date(2026, 12, 2) not in walk_days(fake)
    assert set(walk_days(fake, date(2026, 11, 11))) <= exs_days(fake, date(2026, 11, 11))
    wed_no_exs = [d for d in F.occurrences(ww(fake), date(2027, 6, 30), VAN) if d >= date(2026, 11, 11)
                  and d not in exs_days(fake, date(2026, 11, 11))]
    assert wed_no_exs and not set(wed_no_exs) & set(walk_days(fake))       # 0 Nature Walk on Wednesdays without EXS
    assert len(pushes) == 1 and "11-25(周三)" in pushes[0][1] and "Nature Walk 10:45–11:45" in pushes[0][1]
    assert "不上学,这天不出现" in pushes[0][1]
    # run again: no writes, no pushes
    n = fake.puts
    assert watch.school_days(execute, push, date(2026, 11, 11), path=state, get=ex.store.get, nonce="c") == 0
    assert fake.puts == n and len(pushes) == 1


def test_sync_readback_catches_follower_mismatch_and_ignores_unmarked(env):
    # Red if: read-back ignores attached series (reports ok when iCloud dropped the X- property) / an unmarked ordinary series is changed too
    ex, fake, _snap, _clock = env
    fake.res[W.href_for(WW_UID)] = ("w1", ww_ics(mark=True))
    fake.res[W.href_for("other")] = ("o1", ww_ics(uid="other"))
    out = go(ex, "calendar.school_day_sync", {}, "sd-1")
    assert out.status == "succeeded", out.as_dict()
    assert fake.res[W.href_for("other")][0] == "o1"
    seg = next(s for s in out.receipt.result["segments"] if s.get("follow"))
    ok, info = D.verify_sync({}, {**out.receipt.result}, ex_ctx(ex, fake))
    assert ok, info
    etag, text = fake.res[seg["href"]]
    fake.res[seg["href"]] = (etag, text.replace("X-GIDEON-FOLLOWS:exs\r\n", ""))
    ok, info = D.verify_sync({}, out.receipt.result, ex_ctx(ex, fake))
    assert not ok and "marker" in info["readback"]


def ex_ctx(ex, fake):
    from gideon.core.executor import Context
    return Context(registry=ex.reg, actor="cli", principal="alex", request_id="rb", run=fake.run)


# ---------------- capability calendar.school_follow (migration) ----------------

def test_school_follow_migrates_existing_series_then_replay(env):
    # Red if: migration does not mark / does not cap UNTIL / no-school Wednesdays remain / replay writes again
    ex, fake, _snap, _clock = env
    assert go(ex, "calendar.school_day_sync", {}, "sd-1").status == "succeeded"
    fake.res[W.href_for(WW_UID)] = ("w1", ww_ics(extra="EXDATE;TZID=America/Vancouver:20261216T104500\r\n"))
    out = go(ex, "calendar.school_follow", {"uid": WW_UID}, "mig-1")
    assert out.status == "succeeded", out.as_dict()
    f = ww(fake)
    assert f.target == "exs" and f.until == date(2027, 6, 30)
    assert date(2026, 12, 16) in f.exdates and date(2026, 12, 16) not in f.skip   # old EXDATE the school calendar has not reached yet is kept as a single cancellation
    assert set(walk_days(fake)) <= exs_days(fake) and walk_days(fake)
    n = fake.puts
    assert go(ex, "calendar.school_follow", {"uid": WW_UID}, "mig-1").status == "succeeded" and fake.puts == n
    again = go(ex, "calendar.school_follow", {"uid": WW_UID}, "mig-2")
    assert again.status == "succeeded" and again.receipt.result["written"] is False and fake.puts == n


def test_school_follow_refuses_without_exs_series_or_non_school_days(env):
    # Red if: changes anyway when the EXS series cannot be read (would drop every occurrence as no-school) / a Saturday series gets attached
    ex, fake, _snap, _clock = env
    fake.res[W.href_for(WW_UID)] = ("w1", ww_ics())
    out = go(ex, "calendar.school_follow", {"uid": WW_UID}, "mig-x")
    assert out.status == "failed" and "not one" in out.message and fake.puts == 0
    assert go(ex, "calendar.school_day_sync", {}, "sd-1").status == "succeeded"
    fake.res[W.href_for("sat")] = ("s1", ww_ics(first="20261114T104500", uid="sat", rrule="FREQ=WEEKLY;BYDAY=SA"))
    out = go(ex, "calendar.school_follow", {"uid": "sat"}, "mig-sat")
    assert out.status == "failed" and "school days" in out.message
    assert go(ex, "calendar.school_follow", {"uid": "nope"}, "mig-none").status == "failed"


def test_school_follow_412_is_failed_not_unknown(env):
    # Red if: just edited by someone else (412) is recorded as unknown / their change is overwritten
    ex, fake, _snap, _clock = env
    assert go(ex, "calendar.school_day_sync", {}, "sd-1").status == "succeeded"
    fake.res[W.href_for(WW_UID)] = ("w1", ww_ics())
    fake.fail_next_put_with = 412
    out = go(ex, "calendar.school_follow", {"uid": WW_UID}, "mig-412")
    assert out.status == "failed" and F.parse(fake.res[W.href_for(WW_UID)][1], VAN) is None


# ---------------- creating events: calendar.create_recurring runs the decision subgraph ----------------

NEW = {"title": "Library Visit", "date": "2026-11-11", "start": "10:45", "duration_min": "60", "rrule": "FREQ=WEEKLY;BYDAY=WE",
       "location": "EXS", "holiday_shift": "true"}


def test_create_recurring_school_source_follows_exs(env, monkeypatch):
    # Red if: a school-source class-hours activity is created as a standalone series (no marker / no school year end / present on no-school days / still shifted around holidays) / read-back not ok
    ex, fake, snap, _clock = env
    snap["events"] = [HERO, FAIR, PROD_WED, PJ, CONCERT]
    assert go(ex, "calendar.school_day_sync", {}, "sd-1").status == "succeeded"
    monkeypatch.setattr(F, "judge_real", lambda req, t: pytest.fail("a school source should not ask the model"))
    monkeypatch.setattr(W, "school_open", lambda ctx, d: pytest.fail("following school days should not also shift day by day"))
    out = go(ex, "calendar.create_recurring", {**NEW, "source": "klasso"}, "cr-1")
    assert out.status == "succeeded", out.as_dict()
    r = out.receipt.result
    assert r["follows"] == "exs" and r["follow_by"] == "rule" and "2026-11-25" in r["skipped"] and not r["shifts"]
    f = F.parse(fake.res[r["href"]][1], VAN)
    occ = [d for d in F.occurrences(f, date(2027, 6, 30), VAN) if d not in f.exdates]
    assert f.until == date(2027, 6, 30) and occ and set(occ) <= exs_days(fake)


def test_create_recurring_plain_when_outside_hours_or_said_none(env, monkeypatch):
    # Red if: an after-school class / one said not to follow gets attached
    ex, fake, _snap, _clock = env
    assert go(ex, "calendar.school_day_sync", {}, "sd-1").status == "succeeded"
    monkeypatch.setattr(W, "school_open", lambda ctx, d: True)
    monkeypatch.setattr(F, "judge_real", lambda req, t: pytest.fail("should not ask the model"))
    a = go(ex, "calendar.create_recurring", {**NEW, "start": "15:30", "title": "Swim"}, "cr-a")
    b = go(ex, "calendar.create_recurring", {**NEW, "follows": "none", "title": "Doctor"}, "cr-b")
    for o in (a, b):
        assert o.status == "succeeded", o.as_dict()
        assert o.receipt.result["follows"] == "" and "X-GIDEON-FOLLOWS" not in fake.res[o.receipt.result["href"]][1]


def test_create_recurring_unknown_source_model_then_fallback(env, monkeypatch):
    # Red if: model not asked for an unclear source / attached although the model says no / no fallback when the model fails to answer (blocks creation)
    ex, fake, _snap, _clock = env
    assert go(ex, "calendar.school_day_sync", {}, "sd-1").status == "succeeded"
    monkeypatch.setattr(W, "school_open", lambda ctx, d: True)
    asked = []
    monkeypatch.setattr(F, "judge_real", lambda req, t: asked.append(req["title"]) or False)
    a = go(ex, "calendar.create_recurring", {**NEW, "title": "Speech therapy"}, "cr-m")
    assert a.status == "succeeded" and a.receipt.result["follows"] == "" and asked == ["Speech therapy"]
    monkeypatch.setattr(F, "judge_real", lambda req, t: None)
    b = go(ex, "calendar.create_recurring", {**NEW, "title": "Nature Walk"}, "cr-f")
    assert b.status == "succeeded", b.as_dict()
    assert (b.receipt.result["follows"], b.receipt.result["follow_by"]) == ("exs", "fallback")


def test_create_recurring_explicit_follow_on_weekend_refused(env):
    # Red if: explicitly follows EXS but on Saturday, created anyway (never a school day = never occurs)
    ex, fake, _snap, _clock = env
    assert go(ex, "calendar.school_day_sync", {}, "sd-1").status == "succeeded"
    n = fake.puts
    o = go(ex, "calendar.create_recurring", {**NEW, "date": "2026-11-14", "rrule": "FREQ=WEEKLY;BYDAY=SA", "follows": "exs"}, "cr-sa")
    assert o.status == "failed" and "上学日" in o.message and fake.puts == n


def test_conf_follow_group_must_point_to_segments(tmp_path):
    # Red if: a mistyped segment key in [follow] still loads (the followed group is then empty forever = attached activities all removed)
    bad = (ROOT / "config/school_day.toml").read_text().replace('exs = ["exs-mth", "exs-fri"]', 'exs = ["exs-mth", "nope"]')
    p = tmp_path / "sd.toml"
    p.write_text(bad)
    with pytest.raises(ValueError, match="follow"):
        D.load_conf(p)
    assert dict(D.load_conf().follow) == {"exs": ("exs-mth", "exs-fri")}


# ---------------- fixed in dev-review round 1 ----------------

class HidingCalDAV(FakeCalDAV):
    """REPORT omits resources in hidden (mimics iCloud: a series fully EXDATEd from today falls outside the time range)."""
    def __init__(self):
        super().__init__()
        self.hidden: set[str] = set()

    def run(self, argv, input=None, timeout=60):
        rc, out, err = super().run(argv, input, timeout)
        import json as _j
        j = _j.loads(out)
        if "resources" in j:
            j["resources"] = [r for r in j["resources"] if r["href"] not in self.hidden]
            out = _j.dumps(j, ensure_ascii=False) + "\n"
        return rc, out, err


def test_fully_skipped_follower_still_found_via_registry(env, tmp_path):
    # Red if: once an attached series is fully EXDATEd from today and REPORT cannot find it, it is never maintained again (Nature Walk never returns after the calendar is published)
    ex, fake0, snap, clock = env
    fake = HidingCalDAV()
    fake.res = {}
    ex.run = fake.run
    fake.res[W.href_for(WW_UID)] = ("w1", ww_ics(mark=True))
    assert go(ex, "calendar.school_day_sync", {}, "sd-1").status == "succeeded"
    assert F.known() == [W.href_for(WW_UID)]
    fake.hidden.add(W.href_for(WW_UID))
    before = ww(fake).exdates
    snap["events"] = [HERO, FAIR, PROD_WED, PJ, CONCERT]                 # 11-25 becomes a closure: must be able to change it
    clock["now"] = datetime(2026, 11, 11, 7, 15, tzinfo=VAN)
    out = go(ex, "calendar.school_day_sync", {}, "sd-2")
    assert out.status == "succeeded", out.as_dict()
    assert date(2026, 11, 25) in ww(fake).exdates and date(2026, 11, 25) not in before


def test_plan_count_series_not_stretched_to_year_end():
    # Red if: a COUNT=3 series is silently stretched to the school year end once marked (the extra days not judged by EXS either)
    text = ww_ics(rrule="FREQ=WEEKLY;BYDAY=WE;COUNT=3")
    f = F.parse(text, VAN, need_mark=False)
    p = F.plan(f, text, {date(2026, 11, 11), date(2026, 11, 18), date(2026, 11, 25)}, TODAY, date(2027, 6, 30), VAN,
               target="exs", adopt=True)
    g = F.parse(p.text, VAN)
    assert g.until == date(2026, 11, 25) and "COUNT" not in p.text
    assert sorted(set(F.occurrences(g, date(2027, 6, 30), VAN)) - g.exdates) == [date(2026, 11, 11), date(2026, 11, 18),
                                                                                  date(2026, 11, 25)]


def test_plan_drops_override_moved_onto_no_school_day():
    # Red if: an old holiday shift moved 11-18 to 11-19 (Thu), 11-19 is now no-school, yet Nature Walk stays on 11-19
    over = ("END:VEVENT\r\nBEGIN:VEVENT\r\nUID:" + WW_UID + "\r\nRECURRENCE-ID;TZID=America/Vancouver:20261118T104500\r\n"
            "DTSTART;TZID=America/Vancouver:20261119T104500\r\nDTEND;TZID=America/Vancouver:20261119T114500\r\nSUMMARY:Nature Walk\r\n")
    text = ww_ics(extra=over, mark=True)
    f = F.parse(text, VAN)
    p = F.plan(f, text, {date(2026, 11, 11), date(2026, 11, 18), date(2026, 11, 25)}, TODAY, date(2027, 6, 30), VAN)
    g = F.parse(p.text, VAN)
    assert not g.overrides and date(2026, 11, 18) not in g.exdates             # back to the original 11-18 (school day)


def test_create_auto_follow_unavailable_falls_back_to_plain(env, monkeypatch):
    # Red if: auto-attach but the EXS series is not built yet → creation fails entirely (the user did not even ask to attach); explicit exs is still refused
    ex, fake, _snap, _clock = env
    monkeypatch.setattr(W, "school_open", lambda ctx, d: True)
    a = go(ex, "calendar.create_recurring", {**NEW, "source": "klasso"}, "cr-nors")
    assert a.status == "succeeded", a.as_dict()
    assert a.receipt.result["follows"] == "" and "挂不上" in a.receipt.result["follow_why"]
    b = go(ex, "calendar.create_recurring", {**NEW, "title": "X", "follows": "exs"}, "cr-nors-2")
    assert b.status == "failed" and "not one" in b.message


def test_create_retry_412_reads_back_stored_follow_state(env, monkeypatch):
    # Red if: a retry with the same request_id hitting 412 is read back against the recomputed plan (the model answers differently) → reports mismatch although written correctly
    from gideon.core.executor import Context
    ex, fake, _snap, _clock = env
    assert go(ex, "calendar.school_day_sync", {}, "sd-1").status == "succeeded"
    monkeypatch.setattr(W, "school_open", lambda ctx, d: True)
    monkeypatch.setattr(F, "judge_real", lambda req, t: True)
    a = go(ex, "calendar.create_recurring", {**NEW, "title": "Nature Walk"}, "cr-412")
    assert a.status == "succeeded" and a.receipt.result["follows"] == "exs"
    monkeypatch.setattr(F, "judge_real", lambda req, t: False)                  # the model changes its answer the second time
    ctx = Context(registry=ex.reg, actor="cli", principal="alex", request_id="cr-412", run=fake.run,
                  now=lambda: datetime(2026, 11, 10, 7, 15, tzinfo=VAN))
    params = {"title": "Nature Walk", "date": date(2026, 11, 11), "start": time(10, 45), "duration_min": 60,
              "rrule": "FREQ=WEEKLY;BYDAY=WE", "location": "EXS", "holiday_shift": True, "follows": "auto"}
    r = W.create_recurring(params, ctx)
    assert r["already_existed"] and r["follows"] == "exs"
    ok, info = W.verify_create_recurring(params, r, ctx)
    assert ok, info


def test_sync_follower_412_rereads_and_writes_when_plan_same(env):
    # Red if: Nature Walk hits 412 (someone changed an unrelated field) and nothing is written, yet the EXS group was told per the plan "not that day"
    ex, fake, _snap, _clock = env
    fake.res[W.href_for(WW_UID)] = ("w1", ww_ics(mark=True))
    fake.fail_put_at = (5, 412)                                               # write 5 after 4 segments = the attached series
    out = go(ex, "calendar.school_day_sync", {}, "sd-412")
    assert out.status == "succeeded", out.as_dict()
    seg = next(s for s in out.receipt.result["segments"] if s.get("follow"))
    assert seg["action"] == "update" and out.receipt.result["written"] == 5
    assert date(2026, 11, 25) in walk_days(fake) and not set(walk_days(fake)) - exs_days(fake)


def test_sync_follower_412_changed_meanwhile_not_reported_success(env):
    # Red if: the recompute after 412 differs from the plan (teacher just cancelled one) yet reports succeeded → notified per plan but not written
    ex, fake, _snap, _clock = env
    href = W.href_for(WW_UID)
    fake.res[href] = ("w1", ww_ics(mark=True))
    real_run = fake.run

    def run(argv, input=None, timeout=60):
        rc, out, err = real_run(argv, input, timeout)
        if fake.put_attempts == 5 and fake.res[href][0] == "w1":               # someone cancels 12-02 as write 5 gets 412
            fake.res[href] = ("w2", ww_ics(mark=True, extra="EXDATE;TZID=America/Vancouver:20261202T104500\r\n"))
        return rc, out, err
    ex.run = run
    fake.fail_put_at = (5, 412)
    out = go(ex, "calendar.school_day_sync", {}, "sd-412b")
    assert out.status == "unknown", out.as_dict()
    assert "Nature Walk" in out.message and "412" in out.message


def test_teacher_cancel_stays_manual_through_closure_and_reopen():
    # Red if: the teacher-cancelled 12-02 later becomes a closure too → goes into SKIP; lifting the closure restores it automatically
    text = ww_ics(extra="EXDATE;TZID=America/Vancouver:20261202T104500\r\n", mark=True)
    exs = {date(2026, 11, 11), date(2026, 11, 18), date(2026, 11, 25), date(2026, 12, 2), date(2026, 12, 9)}
    end = date(2027, 6, 30)
    p1 = F.plan(F.parse(text, VAN), text, exs - {date(2026, 12, 2)}, TODAY, end, VAN)
    g1 = F.parse(p1.text, VAN)
    assert date(2026, 12, 2) in g1.exdates and date(2026, 12, 2) not in g1.skip
    p2 = F.plan(g1, p1.text, exs, TODAY, end, VAN)
    assert date(2026, 12, 2) in set(F.parse(p2.text or p1.text, VAN).exdates)


def test_adopt_keeps_exdate_beyond_exs_edge_as_manual():
    # Red if: an EXDATE on a day the calendar had not reached at migration is treated as automatic and restored once the calendar gets there
    text = ww_ics(extra="EXDATE;TZID=America/Vancouver:20270113T104500\r\n")
    exs = {date(2026, 11, 11), date(2026, 11, 18), date(2026, 12, 2)}
    p = F.plan(F.parse(text, VAN, need_mark=False), text, exs, TODAY, date(2027, 6, 30), VAN, target="exs", adopt=True)
    g = F.parse(p.text, VAN)
    assert date(2027, 1, 13) in g.exdates and date(2027, 1, 13) not in g.skip
    assert date(2027, 1, 20) in g.skip                                         # a Wednesday the calendar has not reached is still removed for now
    g2 = F.parse(F.plan(g, p.text, exs | {date(2027, 1, 13), date(2027, 1, 20)}, TODAY, date(2027, 6, 30), VAN).text, VAN)
    assert date(2027, 1, 13) in g2.exdates and date(2027, 1, 20) not in g2.exdates


def test_date_valued_exdate_does_not_crash_sync(env):
    # Red if: a VALUE=DATE EXDATE makes parse raise AttributeError and crashes the whole daily reconciliation
    ex, fake, _snap, _clock = env
    fake.res[W.href_for(WW_UID)] = ("w1", ww_ics(mark=True, extra="EXDATE;VALUE=DATE:20261202\r\n"))
    assert date(2026, 12, 2) in ww(fake).exdates
    out = go(ex, "calendar.school_day_sync", {}, "sd-date")
    assert out.status == "succeeded", out.as_dict()
    assert date(2026, 12, 2) not in walk_days(fake)


def test_registry_drops_deleted_and_unmarked(env):
    # Red if: deleted / unmarked series stay in the registry forever, a wasted GET every day
    ex, fake, _snap, _clock = env
    gone, plain = "/cal/gone.ics", W.href_for(WW_UID)
    fake.res[plain] = ("w1", ww_ics())                                        # no marker
    F.remember([gone, plain, "/cal/keep.ics"])
    fake.res["/cal/keep.ics"] = ("k1", ww_ics(mark=True, uid="keep"))
    assert go(ex, "calendar.school_day_sync", {}, "sd-reg").status == "succeeded"
    assert F.known() == ["/cal/keep.ics"]


def test_create_412_registers_stored_follower_and_reads_back_both_ways(env, monkeypatch):
    # Red if: (1) crashed after a successful PUT before registering, and the 412 retry does not register; (2) not attached last time (fallback), attached now, read-back by this EXDATE / UNTIL falsely reports a mismatch
    from gideon.core.executor import Context
    ex, fake, _snap, _clock = env
    assert go(ex, "calendar.school_day_sync", {}, "sd-1").status == "succeeded"
    monkeypatch.setattr(W, "school_open", lambda ctx, d: True)
    ctx = Context(registry=ex.reg, actor="cli", principal="alex", request_id="cr-2w", run=fake.run,
                  now=lambda: datetime(2026, 11, 10, 7, 15, tzinfo=VAN))
    params = {"title": "Nature Walk", "date": date(2026, 11, 11), "start": time(10, 45), "duration_min": 60,
              "rrule": "FREQ=WEEKLY;BYDAY=WE", "location": "EXS", "holiday_shift": False, "follows": "auto"}
    monkeypatch.setattr(F, "judge_real", lambda req, t: False)
    r0 = W.create_recurring(params, ctx)
    assert r0["follows"] == "" and W.verify_create_recurring(params, r0, ctx)[0]
    monkeypatch.setattr(F, "judge_real", lambda req, t: True)                  # changes its answer the second time: attach
    r = W.create_recurring(params, ctx)
    assert r["already_existed"] and r["follows"] == "" and r["skipped"] == []
    ok, info = W.verify_create_recurring(params, r, ctx)
    assert ok, info
    # (1): stored as an attached series, registry lost → 412 retry registers it
    ctx2 = Context(registry=ex.reg, actor="cli", principal="alex", request_id="cr-2r", run=fake.run,
                   now=lambda: datetime(2026, 11, 10, 7, 15, tzinfo=VAN))
    r1 = W.create_recurring({**params, "title": "Library Visit"}, ctx2)
    assert r1["follows"] == "exs"
    F.registry_path().unlink()
    r2 = W.create_recurring({**params, "title": "Library Visit"}, ctx2)
    assert r2["already_existed"] and r2["href"] in F.known()


def test_create_recurring_survives_broken_school_day_conf(env, monkeypatch):
    # Red if: a broken school_day.toml (follow points to a missing segment) → even recurring events unrelated to school cannot be created
    ex, fake, _snap, _clock = env
    monkeypatch.setattr(D, "load_conf", lambda *a, **k: (_ for _ in ()).throw(ValueError("[follow] points to a missing segment")))
    monkeypatch.setattr(W, "school_open", lambda ctx, d: True)
    out = go(ex, "calendar.create_recurring", {**NEW, "title": "Piano", "start": "17:00", "source": "chat"}, "cr-bad")
    assert out.status == "succeeded" and out.receipt.result["follows"] == "", out.as_dict()
    bad = go(ex, "calendar.create_recurring", {**NEW, "title": "Walk", "follows": "exs"}, "cr-bad2")
    assert bad.status == "failed" and "配置" in bad.message
