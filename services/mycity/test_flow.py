# -*- coding: utf-8 -*-
"""Graphs `mycity-watch` / `mycity-calendar`: every conditional edge, the path taken, the flow diagram in the doc;
plus regression locks for leftover defects (OTP email ones are in test_otpmail.py).
Business criteria are in test_watch.py. All fake dependencies, no network."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from gideon.adapters import flowgraph as FG
from services.course_change import flow as CF
from services.mycity import cal_flow as C
from services.mycity import courses as K
from services.mycity import flow as F
from services.mycity import login as L
from services.mycity import readback as R
from services.mycity import theirs as T
from services.mycity import watch as W
from services.mycity.test_watch import (CANTO, HIP, NOW, PHONICS, REF, TZ, Box, World, fake_mail, item, own_event,
                                            plain, series_days_of, EID)

ROOT = Path(__file__).resolve().parents[2]
DOC = ROOT / "docs" / "design" / "mycity-flow.md"
LATER = NOW + timedelta(hours=5)
NEXT_DAY = NOW + timedelta(days=1, hours=5, minutes=5)       # after the next day's opening
UID = "00100001"


def later_time(items, st="16:00", en="16:45"):
    return [dict(i, StartTime=st, EndTime=en) for i in items]


def deps(w: World, now=NOW, *, force=True, sync=None, gate=None):
    return F.Deps(now=now, real=True, force=force, fetch=w.fetch, execute=w.ex, push=w.push, alert=w.alert,
                  lookup=lambda d: None if w.cal is None else list(w.cal.get(d.isoformat(), [])),
                  spot_fetch=lambda eid: w.pages[eid], pw_digest=w.digest, agent=w.agent, save=lambda: None,
                  log=lambda *a: None, gate=gate, sync=sync)


def walk(w: World, now=NOW, **kw):
    return FG.trace(F.Watch(w.st, deps(w, now, **kw)).build(), {})[1]


def run(w: World, now=NOW, *, force=True, sync=None, gate=None):
    return F.run(w.st, deps(w, now, force=force, sync=sync, gate=gate))


# ---------------------------------------------------------------- main graph: every edge

def _fresh():
    return World(PHONICS), NOW, {}


def _idle():
    w = World(PHONICS)
    w.st["login"] = {"ok_at": NOW.timestamp()}
    return w, NOW, {"force": False}


def _resume():
    w, now, kw = _idle()
    w.st["inbox"] = {"courses": [c.snapshot() for c in K.parse(PHONICS)], "tries": 0, "lines": [], "res": {}}
    return w, now, kw


def _bad_pw():
    return World(L.LoginError("Login failure", "password")), NOW, {}


def _http():
    return World(L.LoginError("HTTP 503", "http")), NOW, {}


def _odd():
    return World([{"nope": 1}]), NOW, {}


def _empty():
    w = World(PHONICS)
    w.run()
    w.payload = []
    return w, LATER, {}


def _push_failed():
    w = World(PHONICS)
    w.push.status = "failed"
    return w, NOW, {}


def _stale_spot():
    w, now, kw = _idle()
    w.st["pending"] = [{"cat": W.CATEGORY, "title": "社区课有空位了", "body": "x", "spot": EID, "tries": 1, "at": 1.0}]
    return w, now, kw


LOGIN = ["spots", "gate", "reserve", "fetch"]
SENT = ["queue", "pick_msg", "deliver", "pick_msg", "finish"]
QUIET = ["queue", "pick_msg", "finish"]
CASES = [
    ("first", _fresh, LOGIN + ["parse", "accept", "reconcile", "theirs", "report"] + SENT),
    ("idle", _idle, ["spots", "gate"] + QUIET),
    ("resume", _resume, ["spots", "gate", "reconcile", "theirs", "report"] + SENT),
    ("bad_password", _bad_pw, LOGIN + ["stop_login"] + SENT),
    ("http_failed", _http, LOGIN + ["login_failed"] + QUIET),
    ("unreadable", _odd, LOGIN + ["parse", "format_changed", "queue", "pick_msg", "deliver", "pick_msg", "deliver", "pick_msg", "finish"]),
    ("empty_suspect", _empty, LOGIN + ["parse", "hold_empty"] + QUIET),
    ("push_failed", _push_failed, LOGIN + ["parse", "accept", "reconcile", "theirs", "report", "queue", "pick_msg", "deliver",
                                           "requeue", "pick_msg", "finish"]),
    ("stale_spot", _stale_spot, ["spots", "gate", "queue", "pick_msg", "pick_msg", "finish"]),
]


@pytest.mark.parametrize("name,make,want", CASES, ids=[c[0] for c in CASES])
def test_each_case_walks_its_path(name, make, want):
    # Red if: any route changes destination
    w, now, kw = make()
    assert list(walk(w, now, **kw)) == want


def test_every_main_edge_covered_and_mermaid_in_doc():
    # Red if: an edge is exercised by no case / the graph changed but the doc's mermaid did not
    paths = []
    for _name, make, _want in CASES:
        w, now, kw = make()
        paths.append(walk(w, now, **kw))
    w, now, kw = _fresh()
    app = F.Watch(w.st, deps(w, now, **kw)).build()
    assert FG.missing_edges(app, paths) == []
    assert FG.doc_problem(app, DOC, F.FLOW) is None


# ---------------------------------------------------------------- calendar reconciliation graph: every edge

def cal_walk(w: World, payload, now=NOW, **kw):
    cur = K.current(K.parse(payload), now.date()) if payload else {}
    flow = C.Calendar(cur, w.st, execute=w.ex, lookup=lambda d: None if w.cal is None else list(w.cal.get(d.isoformat(), [])),
                      at=now, real=True, log=lambda *a: None, **kw)
    app = flow.build()
    return app, FG.trace(app, flow.initial())[1]


HEAD = ["pick", "recall"]
MADE = ["decide", "plan", "clash", "claim", "create", "adopt", "follow", "record"]
TAIL = ["pick", "pick_gone", "prune"]


def _c_new():
    return World(), PHONICS, {}


def _c_adopted():
    p = K.parse(PHONICS)[0]
    return World(cal=series_days_of(p)), PHONICS, {}


def _c_same():
    w = World(PHONICS)
    w.run()
    return w, PHONICS, {}


def _c_retime():
    w = World(PHONICS)
    w.run()
    return w, later_time(PHONICS), {}


def _c_unsure():
    w = World(PHONICS)
    w.run()
    w.st["cal"][UID]["main_unsure"] = True
    w.cal = None                                             # calendar unreadable: can't tell whether the main series exists
    return w, PHONICS, {}


def _c_blocked():
    return World(), PHONICS, {"gate": lambda new, today: {"verdict": "held", "unsent": True}}


def _c_unbuildable():
    return World(), later_time(PHONICS, "15:45", "15:47"), {}


def _c_failed():
    return World(fail={"calendar.create_recurring": "failed"}), PHONICS, {}


def _c_gone():
    w = World(PHONICS)
    w.run()
    return w, [], {}


def _c_theirs_pending():
    w = World(PHONICS)
    w.st["cal"] = {UID: {"mode": "adopted", "uid": "alex-made-1", "title": "t"}}
    w.st["theirs_todo"] = {UID: {"uid": "alex-made-1", "title": "t", "base": {}}}
    return w, PHONICS, {}


CAL_CASES = [
    ("new", _c_new, HEAD + MADE + TAIL),
    ("adopted", _c_adopted, HEAD + ["decide", "record"] + TAIL),
    ("same", _c_same, HEAD + ["plan", "follow", "record"] + TAIL),
    ("retime", _c_retime, HEAD + ["plan", "clash", "claim", "create", "adopt", "follow", "clean", "record"] + TAIL),
    ("main_unsure", _c_unsure, HEAD + ["plan", "record"] + TAIL),
    ("clash", _c_blocked, HEAD + ["decide", "plan", "clash", "record"] + TAIL),
    ("unbuildable", _c_unbuildable, HEAD + ["decide", "plan", "clash", "claim", "record"] + TAIL),
    ("create_failed", _c_failed, HEAD + ["decide", "plan", "clash", "claim", "create", "record"] + TAIL),
    ("gone", _c_gone, ["pick", "pick_gone", "retire", "pick_gone", "prune"]),
    ("theirs_pending", _c_theirs_pending, HEAD + ["record"] + TAIL),
]


@pytest.mark.parametrize("name,make,want", CAL_CASES, ids=[c[0] for c in CAL_CASES])
def test_each_calendar_case_walks_its_path(name, make, want):
    # Red if: any route changes destination
    w, payload, kw = make()
    assert list(cal_walk(w, payload, LATER, **kw)[1]) == want


def test_every_calendar_edge_covered_and_mermaid_in_doc():
    paths = []
    for _name, make, _want in CAL_CASES:
        w, payload, kw = make()
        app, path = cal_walk(w, payload, LATER, **kw)
        paths.append(path)
    assert FG.missing_edges(app, paths) == []
    assert FG.doc_problem(app, DOC, C.FLOW) is None


# ---------------------------------------------------------------- healthy only once parsed; an interrupted round continues next time

def test_unreadable_payload_after_outage_does_not_report_recovery():
    # Red if: ok_at recorded on fetch and "can log in again" scheduled, followed by "format changed, calendar paused"
    w = World(L.LoginError("HTTP 503", "http"))
    t0 = NOW.replace(hour=13, minute=0)
    run(w, t0)
    run(w, t0 + timedelta(days=1))
    w.payload = [{"nope": 1}]
    run(w, t0 + timedelta(days=2))
    said = [b for _t, b, _r in w.alert.got]
    assert not any("又能登上了" in b for b in said) and any("格式变了" in b for b in said)
    assert "ok_at" not in w.st["login"] and "retry_at" not in w.st["login"]
    w.payload = PHONICS                                     # report recovery only once readable
    run(w, t0 + timedelta(days=3))
    assert "又能登上了" in w.alert.got[-1][1] and w.st["login"]["ok_at"]


def test_interrupted_processing_is_finished_next_round_without_another_login():
    # Red if: the process dies mid-reconciliation and every later run of the slot is skipped (another code tomorrow) / messages half said
    w = World(PHONICS + HIP)
    real = w.ex

    def dies_on_second_course(cap, params, rid):
        if cap == "calendar.create_recurring" and "Hip" in params["title"]:
            raise SystemExit
        return real(cap, params, rid)
    w.ex = dies_on_second_course
    with pytest.raises(SystemExit):
        run(w, NOW)
    assert w.st["inbox"]["res"] == {"00100001": "created"} and w.push.got == []
    w.ex = real
    assert run(w, NOW + timedelta(minutes=15), force=False) == 0
    assert w.fetches == 1 and "inbox" not in w.st
    [(title, body, _)] = w.push.got
    assert title == "社区课新报名已进日历" and body.count("已加进家庭出行日历") == 2
    assert real.caps().count("calendar.create_recurring") == 2


def test_resume_gives_up_after_three_interruptions_and_says_so():
    # Red if: hits the same error every 15 minutes, redoing forever without telling him
    w = World(PHONICS)

    def boom(cap, params, rid):
        raise RuntimeError("boom")
    w.ex = boom
    for i in range(W.RESUME_MAX):
        with pytest.raises(RuntimeError):
            run(w, NOW + timedelta(minutes=15 * i), force=not i)
    assert run(w, NOW + timedelta(hours=2), force=False) == 1
    assert "inbox" not in w.st and "都中断了" in w.alert.got[-1][1]


# ---------------------------------------------------------------- uncertain ledger entries verified by reading the calendar

def _unknown_create(written: bool):
    w = World(PHONICS, fail={"calendar.create_recurring": "unknown"})
    w.run()
    [maybe] = w.st["maybe"][UID]
    w.ex.fail = {}
    w.payload = later_time(PHONICS)                          # timetable changed next round: recreate with the new signature
    w.cal = {d: [{"uid": maybe["uid"], "summary": maybe["title"], "start": f"{d}T15:45:00-08:00"}]
             for d in maybe["days"]} if written else {}
    w.cal.pop("2027-01-11", None)                            # not readable on the first day adoption looks at (else re-adopted directly, a different path)
    n = len(w.ex.calls)
    w.run(LATER)
    return w, maybe, w.ex.calls[n:]


def test_unknown_series_that_was_written_is_deleted_when_a_new_one_is_built():
    # Red ①: unknown outcome without recording the possibly written UID; after replacement it leaves the ledger and stays forever
    w, maybe, calls = _unknown_create(written=True)
    assert ("calendar.delete_series", maybe["uid"]) in [(c, p.get("uid")) for c, p, _ in calls]
    assert not w.st["cal"][UID]["old"] and "maybe" not in {k for k, v in w.st.items() if v}


def test_unknown_series_that_was_never_written_is_dropped_not_deleted_forever():
    # Red if: deleting what was never written -> delete keeps failing and the course says "calendar not written yet" forever
    w, maybe, calls = _unknown_create(written=False)
    assert "calendar.delete_series" not in [c for c, _, _ in calls] and not w.st["cal"][UID]["old"]
    assert "日历已跟上" in w.push.got[-1][1]


def test_claim_is_saved_before_the_series_is_written():
    # Red ⑤: the ledger saved only after the whole batch; process interrupted after a successful create, course then cancelled -> no entry to clean
    w = World(PHONICS)
    w.run()                                                  # only to get a format sample
    w = World(PHONICS)
    seen = []
    real = w.ex

    def check(cap, params, rid):
        if cap == "calendar.create_recurring":
            seen.append([x["uid"] for x in w.saved.get("maybe", {}).get(UID, [])])
            real(cap, params, rid)
            raise SystemExit                                 # written, process gone before recording
        return real(cap, params, rid)
    w.ex, w.saved = check, {}
    d = deps(w)
    d.save = lambda: w.saved.update(json.loads(json.dumps(w.st)))
    with pytest.raises(SystemExit):
        F.run(w.st, d)
    [[uid]] = seen
    w.st = w.saved                                           # only the ledger that reached disk remains
    w.ex, w.payload = real, HIP                              # next login: this course was withdrawn
    w.cal = {x: [{"uid": uid, "summary": "s", "start": f"{x}T15:45:00-08:00"}] for x in ("2027-01-11", "2027-01-18")}
    w.run(NEXT_DAY)
    assert ("calendar.delete_series", uid) in [(c, p.get("uid")) for c, p, _ in real.calls]


def test_orphan_that_never_got_written_is_not_reported():
    # Red if: it was never on the calendar, yet he is told to go check
    w = World(PHONICS + HIP, fail={"calendar.create_recurring": "unknown"})
    w.run()
    w.payload = HIP
    w.cal = {}
    w.run(datetime(2027, 1, 20, 8, 5, tzinfo=TZ))
    assert not any("之前写了但没读回" in b for _t, b, _r in w.push.got) and UID not in w.st.get("maybe", {})


def test_orphan_of_a_started_course_is_not_deleted_whole():
    # Red if: withdrawn after a few sessions and the whole "maybe written" series is deleted (attended ones too) / he is not told
    w = World(PHONICS + HIP, fail={"calendar.create_recurring": "unknown"})
    w.run()
    w.payload = HIP
    [maybe] = w.st["maybe"][UID]
    w.cal = {d: [{"uid": maybe["uid"], "summary": maybe["title"], "start": f"{d}T15:45:00-07:00"}] for d in maybe["days"]}
    n = len(w.ex.calls)
    w.run(datetime(2027, 1, 20, 8, 5, tzinfo=TZ))
    assert "calendar.delete_series" not in w.ex.caps(n)
    assert any("之前写了但没读回" in b for _t, b, _r in w.push.got) and UID not in w.st.get("maybe", {})


def _doubtful_cancel(absent: bool):
    """Cancel of the Jan 25 session has an unknown outcome; next round that session is restored."""
    skip = [i for i in PHONICS if i["ActivityDate"] != "2027-01-25"]
    w = World(PHONICS)
    w.run()
    w.payload = skip
    w.ex.once["calendar.cancel_occurrence"] = "unknown"
    w.run(LATER)
    rec = w.st["cal"][UID]
    assert rec["doubt"] == ["2027-01-25"] and "没读回确认" in w.push.got[-1][1]
    days = series_days_of(K.parse(PHONICS)[0], uid=rec["uid"])
    if absent:
        days.pop("2027-01-25")
    w.cal, w.payload = days, PHONICS
    n = len(w.ex.calls)
    w.run(NOW + timedelta(hours=11))
    return w, w.ex.calls[n:]


def test_unconfirmed_cancel_that_happened_gets_a_makeup_when_class_returns():
    # Red ②: EXDATE written but read-back unknown; on restore it is assumed still on the series (one session missing yet "up to date")
    w, calls = _doubtful_cancel(absent=True)
    assert [(c, p["date"]) for c, p, _ in calls if c != "calendar.update_event"] == [("calendar.create_event", "2027-01-25")]
    assert "doubt" not in w.st["cal"][UID]


def test_unconfirmed_cancel_that_did_not_happen_adds_nothing():
    # Red if: read-back shows it still on the series, yet a separate one is created (duplicate)
    w, calls = _doubtful_cancel(absent=False)
    assert [c for c, _, _ in calls if c != "calendar.update_event"] == [] and "doubt" not in w.st["cal"][UID]


@pytest.mark.parametrize("deleted", [True, False])
def test_unconfirmed_main_delete_is_checked_before_reusing_the_uid(deleted):
    # Red ③: main delete unknown still keeps the entry; the returning course reuses the deleted UID and says the calendar is up to date
    w = World(PHONICS + HIP)
    w.run()
    uid = w.st["cal"][UID]["uid"]
    w.payload = HIP
    w.ex.once["calendar.delete_series"] = "unknown"
    w.run(LATER)
    assert w.st["cal"][UID]["main_unsure"] is True
    w.cal = {} if deleted else series_days_of(K.parse(PHONICS)[0], uid=uid)
    w.payload = PHONICS + HIP
    n = len(w.ex.calls)
    w.run(NOW + timedelta(hours=11))
    made = [r for c, _, r in w.ex.calls[n:] if c == "calendar.create_recurring"]
    assert (len(made) == 1 and made[0].endswith("-v1")) if deleted else made == []
    assert (w.st["cal"][UID]["uid"] != uid) == deleted and "main_unsure" not in w.st["cal"][UID]


def _lost_state(theirs_on_cancelled=False):
    """Series created (Jan 25 cancelled, Feb 17 added separately), then state lost; Jan 25 is restored."""
    makeup = item(UID, "2027-02-17", "15:45", "16:30", PHONICS[0]["EventName"])
    skip = [i for i in PHONICS if i["ActivityDate"] != "2027-01-25"] + [makeup]
    w = World(skip)
    w.run()
    rec = dict(w.st["cal"][UID])
    [(key, xuid)] = rec["extra"].items()
    full = K.parse(PHONICS + [makeup])[0]
    days = series_days_of(K.parse(PHONICS)[0], uid=rec["uid"])
    days.pop("2027-01-25")
    days.pop("2027-02-15", None)
    days["2027-02-17"] = [own_event(full, "2027-02-17", uid=xuid)]
    if theirs_on_cancelled:
        days["2027-01-25"] = [own_event(full, "2027-01-25")]
    w.st, w.cal, w.payload = {}, days, PHONICS + [makeup]
    n = len(w.ex.calls)
    w.run(LATER)
    return w, w.ex.calls[n:], key, xuid


def test_recovering_own_series_also_recovers_cancelled_days_and_extras():
    # Red ④: only the UID re-adopted, cancelled days forgotten -> restored session missing; added one forgotten -> not recognised as ours
    w, calls, key, xuid = _lost_state()
    assert [(c, p["date"]) for c, p, _ in calls if c == "calendar.create_event"] == [("calendar.create_event", "2027-01-25")]
    assert w.st["cal"][UID]["extra"][key] == xuid


def test_recovery_does_not_duplicate_the_session_alex_added_himself():
    # Red if: on the cancelled day Alex had added that session, and after re-adoption another one is created
    w, calls, _key, _xuid = _lost_state(theirs_on_cancelled=True)
    assert [c for c, _, _ in calls if c == "calendar.create_event"] == []
    assert "2027-01-25T15:45" in w.st["cal"][UID]["covered"]


# ---------------------------------------------------------------- adoption / covered

def test_alternate_week_series_is_not_adopted():
    # Red ①: only first and last checked, so an alternate-week series / mid-series exception is also taken as the whole course
    p = K.parse(PHONICS)[0]
    w = World(PHONICS, cal={d: v for i, (d, v) in enumerate(series_days_of(p).items()) if i % 2 == 0 or d == p.last})
    w.run()
    assert w.st["cal"][UID]["mode"] == "hold" and w.ex.calls == []
    assert "那次没排" in w.push.got[0][1]


def _covered(after: list):
    p = K.parse(PHONICS)[0]
    w = World(PHONICS, cal={"2027-01-11": [own_event(p, "2027-01-11")]})
    w.run()
    assert w.st["cal"][UID]["covered"] == ["2027-01-11T15:45"]
    w.cal = {"2027-01-11": after}
    n = len(w.ex.calls)
    w.run(LATER)
    return w, w.ex.calls[n:]


def test_session_is_added_back_after_alex_deletes_his_own_entry():
    # Red ②: covered kept forever once recorded; after he deletes that entry the session is missing forever
    w, calls = _covered([])
    assert [(c, p["date"]) for c, p, _ in calls] == [("calendar.create_event", "2027-01-11")]
    assert w.st["cal"][UID]["covered"] == []


def test_session_alex_moved_is_told_once_not_duplicated():
    # Red if: he retimed that entry and it is silently skipped / another one is added
    p = K.parse(PHONICS)[0]
    moved = own_event(p, "2027-01-11", start="2027-01-11T10:00:00-08:00", end="2027-01-11T11:00:00-08:00")
    w, calls = _covered([moved])
    assert calls == [] and "对不全了" in w.push.got[-1][1] and plain(w.push.got[-1][1]) is None
    n = len(w.push.got)
    w.run(NOW + timedelta(hours=11))
    assert len(w.push.got) == n


def test_reenrolled_after_midterm_drop_is_rebuilt_with_force():
    # Red ③: withdrawn then re-enrolled; old series' attended sessions remain, creation without force_new is blocked by fuzzy-name dedup and the rest never comes back
    w = World(PHONICS + HIP)
    w.run()
    w.payload = HIP
    w.run(datetime(2027, 1, 20, 8, 5, tzinfo=TZ))
    assert UID not in w.st["cal"]
    w.payload = PHONICS + HIP
    n = len(w.ex.calls)
    w.run(datetime(2027, 1, 27, 8, 5, tzinfo=TZ))
    [create] = [p for c, p, _ in w.ex.calls[n:] if c == "calendar.create_recurring"]
    assert create["force_new"] is True


def test_dropped_and_reenrolled_the_same_day_gets_the_cancelled_sessions_back():
    # Red ③: withdrawn and re-enrolled the same day; after re-adopting the old series, self-cancelled sessions never return yet "calendar up to date"
    w = World(PHONICS + HIP)
    w.run()
    uid = w.st["cal"][UID]["uid"]
    w.payload = HIP
    w.run(datetime(2027, 1, 18, 18, 0, tzinfo=TZ))             # today's session has started: cancel only later ones
    w.cal = {"2027-01-18": [own_event(K.parse(PHONICS)[0], "2027-01-18", uid=uid, recurrence_id="20270118T154500")]}
    w.payload = PHONICS + HIP
    n = len(w.ex.calls)
    w.run(datetime(2027, 1, 18, 19, 0, tzinfo=TZ))
    back = sorted(p["date"] for c, p, _ in w.ex.calls[n:] if c == "calendar.create_event")
    assert back == ["2027-01-25", "2027-02-01", "2027-02-08", "2027-02-22", "2027-03-01", "2027-03-08"]


# ---------------------------------------------------------------- adopted courses: cancel / retime go to the course_change subgraph

def _at(day, hm):
    return datetime.fromisoformat(f"{day}T{hm}").replace(tzinfo=TZ).isoformat()      # the real calendar carries that day's UTC offset


def _their_series(p):
    return {s.day: [{"uid": "alex-made-1", "summary": p.title, "start": _at(s.day, s.start), "end": _at(s.day, s.end),
                     "recurrence_id": _at(s.day, s.start), "location": p.location}] for s in p.sessions}


def _subgraph(w: World, writes: list, *, events=True):
    """Real subgraph + fake calendar / executor (the criteria are real)."""
    def sync(notice, course, uids):
        def read(start, days):
            end = (start + timedelta(days=days)).isoformat()
            return [e for d, evs in w.cal.items() if start.isoformat() <= d < end for e in evs] if events else None

        def execute(cap, params, rid):
            writes.append((cap, params, rid))
            return {"status": "succeeded", "result": {}, "message": "", "replayed": False}
        cd = CF.Deps(extract=None, read_events=T.theirs_only(read, notice, uids), execute=execute, push=lambda *a: "succeeded",
                     start_undo=lambda b: {"ok": True}, start_ask=lambda b: {}, conf={"course": [course]}, write=True,
                     gate=lambda new, today: {"verdict": "clear"})
        return CF.run(notice, cd, today=NOW.date())
    return sync


def test_dropped_class_in_alex_series_is_cancelled_through_the_subgraph():
    # Red if: an adopted course is cancelled once but his series stays as is (only says "already on the calendar")
    p = K.parse(PHONICS)[0]
    w, writes = World(PHONICS, cal=_their_series(p)), []
    sync = _subgraph(w, writes)
    run(w, NOW, sync=sync)
    assert writes == [] and w.st["cal"][UID]["mode"] == "adopted"
    w.payload = [i for i in PHONICS if i["ActivityDate"] != "2027-01-25"]
    run(w, LATER, sync=sync)
    assert [(c, pp) for c, pp, _ in writes] == [("calendar.cancel_occurrence",
                                                {"uid": "alex-made-1", "occurrence": _at("2027-01-25", "15:45")})]
    body = w.push.got[-1][1]
    assert "停课" in body and "也照着改了" in body and plain(body) is None and "theirs_todo" not in w.st
    assert len(w.push.got) == 2                              # one message per event


def test_subgraph_retries_later_when_calendar_is_unreadable():
    # Red if: calendar unreadable, the snapshot has advanced, and this cancellation is lost forever
    p = K.parse(PHONICS)[0]
    w, writes = World(PHONICS, cal=_their_series(p)), []
    run(w, NOW, sync=_subgraph(w, writes))
    w.payload = [i for i in PHONICS if i["ActivityDate"] != "2027-01-25"]
    run(w, LATER, sync=_subgraph(w, writes, events=False))
    assert writes == [] and len(w.st["theirs_todo"]) == 1 and "还没照着改" in w.push.got[-1][1]
    assert plain(w.push.got[-1][1]) is None
    run(w, NEXT_DAY, sync=_subgraph(w, writes))
    assert [c for c, _, _ in writes] == ["calendar.cancel_occurrence"] and "theirs_todo" not in w.st


def test_changes_are_per_session():
    # Red if: a cancellation reported as a retime / the wrong session cancelled when only one of two the same day is cancelled
    day = "2027-01-11"
    two = PHONICS + [item(UID, day, "13:00", "13:45", PHONICS[0]["EventName"])]
    old = K.parse(two)[0]
    new = K.parse(later_time(PHONICS[1:2]) + [PHONICS[0]] + PHONICS[3:] + [item(UID, "2027-03-20", "15:45", "16:30",
                                                                               PHONICS[0]["EventName"])])[0]
    got = [(x["kind"], x["date"], x.get("orig_start"), x.get("new_start")) for x in T.changes(old, new, NOW.date())[0]]
    assert got == [("cancel", day, "13:00", None), ("move", "2027-01-18", None, "16:00"), ("cancel", "2027-01-25", None, None),
                   ("add", "2027-03-20", None, "15:45")]


def test_sync_real_keeps_own_series_out_and_merges_the_notice(monkeypatch):
    # Red if: the subgraph targets this service's own series / sends another after-the-fact notice
    pushed, seen = [], {}
    day = [{"uid": u, "start": "2027-01-11T10:00:00"} for u in ("gideon-myr-1-x", "w", "other")]
    base = CF.Deps(extract=None, read_events=lambda s, n: day, execute=None,
                   push=lambda *a: pushed.append(a), start_undo=None, start_ask=None, conf={"course": [{"key": "a"}]})
    monkeypatch.setattr(CF, "real_deps", lambda write: replace(base))

    def fake_run(notice, d):
        seen.update(events=d.read_events(date(2027, 1, 1), 1), conf=d.conf, push=d.push("t", "b", "c", "r"))
        return {"status": "done"}
    monkeypatch.setattr(CF, "run", fake_run)
    notice = {"changes": [{"kind": "cancel", "date": "2027-01-11"}]}
    assert T.sync_real(False)(notice, {"key": "b"}, ["w"]) == {"status": "done"}
    assert [e["uid"] for e in seen["events"]] == ["w"] and [c["key"] for c in seen["conf"]["course"]] == ["a", "b"] and pushed == []
    T.sync_real(False)({"changes": [{"kind": "add", "date": "2027-01-11"}]}, {"key": "b"}, ["w"])     # added session: other plans must be visible too (dedup)
    assert [e["uid"] for e in seen["events"]] == ["w", "other"]


def test_fetch_real_excludes_mail_present_before_the_password_was_sent(monkeypatch):
    # Red ①: OTP emails already in the mailbox not recorded before submitting the password
    class Seen(Box):
        def existing(self, now):
            return ["stale-key"]
    box, got = Seen(), {}

    def wait(b, since, used, log):
        got["used"] = list(used)
        return "123456", REF
    fake_mail(monkeypatch, box, wait)
    monkeypatch.setattr(W.L, "read_password", lambda: "pw")

    def session(fn, *, user, password, otp, log):
        assert password() == "pw"
        return otp(1000.0)
    monkeypatch.setattr(W.L, "session", session)
    W.fetch_real({"used_otp": ["old"]}, log=lambda *a: None)
    assert got["used"] == ["old", "stale-key"] and box.closed


# ---------------------------------------------------------------- adopted courses: corner cases

def _adopted():
    p = K.parse(PHONICS)[0]
    w, writes = World(PHONICS, cal=_their_series(p)), []
    run(w, NOW, sync=_subgraph(w, writes))
    assert w.st["cal"][UID]["mode"] == "adopted" and writes == []
    return w, writes


def test_only_the_adopted_series_is_touched():
    # Red if: the adopted entry is gone that day, another same-title series is found and cancelled
    w, writes = _adopted()
    [mine] = w.cal["2027-01-25"]
    w.cal["2027-01-25"] = [dict(mine, uid="someone-else")]
    w.payload = [i for i in PHONICS if i["ActivityDate"] != "2027-01-25"]
    run(w, LATER, sync=_subgraph(w, writes))
    assert writes == [] and "theirs_todo" not in w.st


def test_pending_change_is_dropped_when_the_class_comes_back():
    # Red if: an old notice stored and replayed: the class was restored, yet cancelled once the calendar is readable
    w, writes = _adopted()
    w.payload = [i for i in PHONICS if i["ActivityDate"] != "2027-01-25"]
    run(w, LATER, sync=_subgraph(w, writes, events=False))
    w.payload = PHONICS
    run(w, NEXT_DAY, sync=_subgraph(w, writes))
    assert writes == [] and "theirs_todo" not in w.st


@pytest.mark.parametrize("payload,cap", [
    (PHONICS + [item(UID, "2027-01-20", "15:45", "16:30", PHONICS[0]["EventName"])], "calendar.create_event"),
    (later_time(PHONICS[:1]) + PHONICS[1:], "calendar.move_occurrence"),
], ids=["mid_added", "first_retimed"])
def test_change_that_makes_adoption_incomplete_still_reaches_his_series(payload, cap):
    # Red if: reconciliation first re-judges adoption as "incomplete" by the new timetable, the follow step is skipped and the snapshot advances -> change lost
    w, writes = _adopted()
    w.payload = payload
    run(w, LATER, sync=_subgraph(w, writes))
    assert [c for c, _, _ in writes] == [cap] and w.st["cal"][UID]["mode"] == "adopted"


def test_held_change_is_not_reported_as_followed():
    # Red if: clashes with another plan and awaits a card, yet says "also updated" / one written and one not, yet says done
    w, _ = _adopted()
    w.payload = later_time(PHONICS[:2]) + PHONICS[2:]
    run(w, LATER, sync=lambda n, c, u: {"status": "done", "held": [{}], "fresh": [{}]})
    body = w.push.got[-1][1]
    assert "没改好" in body and "也照着改了" not in body and plain(body) is None


def test_end_time_only_change_is_told_not_silently_dropped():
    # Red if: only the end time changed, start-time comparison sees nothing, his entry stays stale and nobody tells him
    w, writes = _adopted()
    w.payload = [PHONICS[0], dict(PHONICS[1], EndTime="17:00")] + PHONICS[2:]
    run(w, LATER, sync=_subgraph(w, writes))
    body = w.push.got[-1][1]
    assert writes == [] and "结束时间改了" in body and plain(body) is None and "theirs_todo" not in w.st


@pytest.mark.parametrize("day", ["2027-01-11", "2027-01-18"])
def test_second_session_of_a_day_must_be_in_his_series_too(day):
    # Red if: only checks whether his entry exists that day, adopting the whole course though a second same-day session is missing (the first day's too)
    two = K.parse(PHONICS + [item(UID, day, "17:00", "17:45", PHONICS[0]["EventName"])])[0]
    days = series_days_of(two)
    days[day] = [own_event(two, day, start=f"{day}T15:45:00-08:00")]
    look = lambda d: days.get(d.isoformat(), [])
    assert "没排" in W._series_short(two, own_event(two, "2027-01-11"), look, "2027-01-11")


# ---------------------------------------------------------------- uncertain ledger entries: corner cases

def test_main_delete_is_checked_against_the_schedule_it_was_built_from():
    # Red if: the weekday changed when the course returned, the old UID is not found on new days -> taken as deleted, old series stays forever
    w = World(PHONICS + HIP)
    w.run()
    uid = w.st["cal"][UID]["uid"]
    w.payload = HIP
    w.ex.once["calendar.delete_series"] = "unknown"
    w.run(LATER)
    w.cal = series_days_of(K.parse(PHONICS)[0], uid=uid)
    tuesdays = [dict(i, ActivityDate=(date.fromisoformat(i["ActivityDate"]) + timedelta(days=1)).isoformat()) for i in PHONICS]
    w.payload = tuesdays + HIP
    n = len(w.ex.calls)
    w.run(NOW + timedelta(hours=11))
    assert ("calendar.delete_series", uid) in [(c, p.get("uid")) for c, p, _ in w.ex.calls[n:]]


def test_orphan_left_over_until_the_class_started_is_not_deleted():
    # Red if: delete failed before the start, and afterwards the whole series is still deleted from the old entry (attended sessions gone too)
    w = World(PHONICS + HIP, fail={"calendar.create_recurring": "unknown"})
    w.run()
    [maybe] = w.st["maybe"][UID]
    w.ex.fail = {"calendar.delete_series": "failed"}
    w.payload = HIP
    w.cal = {d: [{"uid": maybe["uid"], "summary": maybe["title"], "start": f"{d}T15:45:00-07:00"}] for d in maybe["days"]}
    w.run(LATER)
    assert w.st["cal"][UID]["old"]
    w.ex.fail = {}
    n = len(w.ex.calls)
    w.run(datetime(2027, 1, 20, 8, 5, tzinfo=TZ))
    assert "calendar.delete_series" not in w.ex.caps(n) and UID not in w.st["cal"]
    assert any("之前写了但没读回" in b for _t, b, _r in w.push.got)


def test_replaying_an_unknown_create_keeps_its_parameters():
    # Red if: A→B→A with two unknown outcomes, the third round adds force_new to A's old request_id -> rejected "已用于另一个请求"
    w, got = World(PHONICS, fail={"calendar.create_recurring": "unknown"}), []
    real = w.ex

    def spy(cap, params, rid):
        r = real(cap, params, rid)
        got.append((cap, rid, r[0]))
        return r
    w.ex = spy
    for when, payload in ((NOW, PHONICS), (LATER, later_time(PHONICS)), (NEXT_DAY, PHONICS)):
        w.payload = payload
        w.run(when)
    mine = [(rid, st) for cap, rid, st in got if cap == "calendar.create_recurring"]
    assert mine[0][0] == mine[2][0] and [st for _r, st in mine] == ["unknown"] * 3


def test_cancel_of_the_last_session_can_still_be_confirmed():
    # Red if: only future days are used to prove the series exists, so an unknown cancel of the last session can never be verified
    c = K.parse(PHONICS)[0]
    rec = {"uid": "u", "kind": "series", "doubt": [c.last]}
    R.settle_doubt(c, rec, lambda d: [] if d.isoformat() == c.last else [{"uid": "u"}], date.fromisoformat(c.last))
    assert "doubt" not in rec and rec["cancelled"] == [c.last]


def test_recovery_finds_a_makeup_that_left_the_schedule():
    # Red if: an added one on another weekday, later removed from the timetable, is invisible on re-adoption -> never deleted
    c = K.parse(PHONICS)[0]
    rec = {"sig": K.sig(c), "kind": "series", "uid": "gideon-myr-x", "rid": "myr-x"}
    extra = {"uid": "gideon-myr-x-e20270217", "start": "2027-02-17T15:45:00-08:00"}
    days = {d: [{"uid": "gideon-myr-x", "start": f"{d}T15:45:00-08:00"}] for d in K.series_days(c)} | {"2027-02-17": [extra]}
    single, ranged = [], []

    def read(start, n):
        ranged.append(n)
        end = (start + timedelta(days=n)).isoformat()
        return [e for d, evs in days.items() if start.isoformat() <= d < end for e in evs]
    look = R.Lookup(lambda d: single.append(d) or [], read, 62)
    R.recover(c, rec, look, NOW.date())
    assert rec["extra"] == {"2027-02-17T15:45": extra["uid"]} and "cancelled" not in rec
    assert single == [] and len(ranged) == 2 and max(ranged) <= 62          # red if: 90+ day-by-day reads / one read over the limit and truncated


def test_recovery_falls_back_to_schedule_days_when_the_range_read_fails():
    # Red if: an unreadable range recognises nothing / falls back to reading the whole range day by day (90+ reads)
    c = K.parse(PHONICS)[0]
    rec, single = {"sig": K.sig(c), "kind": "series", "uid": "gideon-myr-x", "rid": "myr-x"}, []
    R.recover(c, rec, R.Lookup(lambda d: single.append(d) or [], lambda s, n: None, 62), NOW.date())
    assert len(single) <= len(c.sessions) + 1 and rec["cancelled"]


# ---------------------------------------------------------------- more corner cases

def test_added_day_does_not_expose_another_series_moved_off_the_cancelled_day():
    # Red if: one notice both cancels and adds, another same-name series moved from the cancelled day to the added day gets cancelled by original day
    notice = {"changes": [{"kind": "cancel", "date": "2027-01-25"}, {"kind": "add", "date": "2027-01-27"}]}
    other = {"uid": "other", "start": _at("2027-01-27", "15:45"), "recurrence_id": _at("2027-01-25", "15:45")}
    assert T.theirs_only(lambda s, n: [other], notice, ["mine"])(date(2027, 1, 1), 40) == []


def test_orphan_cleanup_uses_up_the_generation():
    # Red if: re-enrolment reuses the same request_id and the executor replays the old success receipt -> ledger holds a deleted UID
    st = {"maybe": {UID: [{"rid": f"myr-{UID}-abcd-v2", "uid": "u", "title": "t", "days": ["2027-03-01"], "maybe": True}]}}
    R.orphans(st, {}, UID, NOW.date(), lambda d: [])
    assert st["gens"][UID] == 2


def test_card_left_open_is_called_stale_when_the_schedule_moves_again():
    # Red if: conflict card still open, timetable changed back, tapping approve writes the old timetable
    w, _ = _adopted()
    w.payload = later_time(PHONICS[:2]) + PHONICS[2:]
    held = lambda n, c, u: {"status": "done", "held": [{}]}
    run(w, LATER, sync=held)
    assert UID in w.st["theirs_cards"]
    w.payload = PHONICS
    run(w, NEXT_DAY, sync=lambda n, c, u: {"status": "done"})
    body = w.push.got[-1][1]
    assert "别点同意" in body and plain(body) is None and "theirs_cards" not in w.st


def test_unknown_replay_is_not_reported_as_followed():
    # Red if: the subgraph puts a replayed unknown in dups and it counts as written, saying "also updated"
    w, _ = _adopted()
    w.payload = [i for i in PHONICS if i["ActivityDate"] != "2027-01-25"]
    run(w, LATER, sync=lambda n, c, u: {"status": "done", "dups": [{"status": "unknown", "kind": "cancel"}]})
    body = w.push.got[-1][1]
    assert "没改好" in body and "也照着改了" not in body


def test_room_change_is_not_claimed_as_followed():
    # Red if: one class cancelled and the room changed too; only the cancellation is applied yet the whole course says "also updated"
    w, writes = _adopted()
    w.payload = [dict(i, VenueDetails="Gym") if i["ActivityDate"] == "2027-02-01" else i
                 for i in PHONICS if i["ActivityDate"] != "2027-01-25"]
    run(w, LATER, sync=_subgraph(w, writes))
    body = w.push.got[-1][1]
    assert [c for c, _, _ in writes] == ["calendar.cancel_occurrence"]
    assert "地点 / 教室改了" in body and "也照着改了" not in body and plain(body) is None


def test_added_makeup_is_remembered_and_its_removal_is_told():
    # Red if: the added session got a different UID and is invisible when removed later -> silently left on the calendar
    w, writes = _adopted()
    extra = item(UID, "2027-01-20", "15:45", "16:30", PHONICS[0]["EventName"])
    w.payload = PHONICS + [extra]
    run(w, LATER, sync=_subgraph(w, writes))
    [(_cap, params, _rid)] = writes
    [added] = w.st["cal"][UID]["also"]
    w.cal["2027-01-20"] = [{"uid": added, "summary": params["title"], "start": _at("2027-01-20", "15:45"),
                            "end": _at("2027-01-20", "16:30"), "location": "x"}]
    w.payload = PHONICS
    run(w, NEXT_DAY, sync=_subgraph(w, writes))
    assert len(writes) == 1 and "没改好" in w.push.got[-1][1]


def test_same_day_session_from_another_uid_is_recorded():
    # Red if: adoption filled in with a same-name single entry but only the series UID is recorded, so the follow step misses it on cancel
    p = K.parse(PHONICS)[0]
    cal = _their_series(p)
    cal["2027-01-25"] = [{"uid": "one-off", "summary": p.title, "start": _at("2027-01-25", "15:45"),
                          "end": _at("2027-01-25", "16:30"), "location": p.location}]
    w = World(PHONICS, cal=cal)
    run(w, NOW)
    assert w.st["cal"][UID]["also"] == ["one-off"]


def test_recovered_entry_that_is_deleted_with_unknown_result_is_read_back():
    # Red if: the "maybe" mark removed after verifying it is on the calendar, then delete succeeds but returns unknown -> stuck forever
    rec = {"old": [{"uid": "u", "rid": "r", "days": ["2027-01-18"], "maybe": True}]}
    assert R.drop_ghosts(rec, lambda d: [{"uid": "u"}]) == [] and rec["old"][0]["maybe"]
    assert R.drop_ghosts(rec, lambda d: []) == [] and rec["old"] == []


def test_recovery_restores_retimed_sessions_and_extra_details():
    # Red if: an individually retimed session not re-adopted (not restored when the timetable reverts); missing end time / place baseline for added ones
    c = K.parse(PHONICS)[0]
    rec = {"sig": K.sig(c), "kind": "series", "uid": "gideon-myr-x", "rid": "myr-x"}
    days = {d: [{"uid": "gideon-myr-x", "start": _at(d, "15:45"), "end": _at(d, "16:30"), "location": c.location}]
            for d in K.series_days(c)}
    days["2027-01-18"] = [{"uid": "gideon-myr-x", "start": _at("2027-01-18", "17:00"), "end": _at("2027-01-18", "17:45"),
                           "location": c.location}]
    days["2027-02-08"].append({"uid": "gideon-myr-x-e1", "start": _at("2027-02-08", "18:00"),
                               "end": _at("2027-02-08", "18:45"), "location": "Gym"})
    assert R.recover(c, rec, lambda d: days.get(d.isoformat(), []), NOW.date()) is True
    assert rec["over"] == {"2027-01-18": ["17:00", "17:45", c.location]}
    assert rec["extra_h"] == {"2027-02-08T18:00": K._h(["18:45", "Gym"])}


def test_unreadable_day_during_recovery_is_retried_next_round():
    # Red if: one day unreadable at re-adoption, later reconciled as if the ledger were complete, session missing forever
    c = K.parse(PHONICS)[0]
    w = World(PHONICS)
    w.run()
    uid = w.st["cal"][UID]["uid"]
    w.st = {}
    w.cal = series_days_of(c, uid=uid)
    w.cal.pop("2027-01-25")
    broken = {"2027-01-25"}
    look = lambda d: None if d.isoformat() in broken else w.cal.get(d.isoformat(), [])
    d = deps(w, LATER)
    d.lookup = look
    F.run(w.st, d)
    assert w.st["cal"][UID]["recover"] is True
    broken.clear()
    d = deps(w, NEXT_DAY)
    d.lookup = look
    F.run(w.st, d)
    assert "recover" not in w.st["cal"][UID]
