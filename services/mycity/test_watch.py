# -*- coding: utf-8 -*-
"""mycity-watch runs (watch.py): calendar reconciliation / change alerts / login cadence and backoff / push resend / agent fallback / spot subscriptions / OTP email trashing.
All fake dependencies (executor, calendar, push, course page, login), no network. Family-facing strings asserted below are Chinese by design."""
import fcntl
import json
import os
import stat
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[2]
for _p in (ROOT, ROOT / "src"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from gideon import plainout
from services.mycity import courses as K
from services.mycity import login as L
from services.mycity import otpmail as O
from services.mycity import watch as W

TZ = ZoneInfo("America/Vancouver")
NOW = datetime(2026, 12, 6, 8, 5, tzinfo=TZ)
EID = "6b1f5c2e-0a4d-4c55-9a3e-1f2e3d4c5b6a"


def item(no, day, st, en, name, venue="Southside Community Hall", room="Annex", addr="9020 Maple Rd, Example City, V0X 1A1"):
    return {"ClientName": "Mia Smith", "ActivityDate": day, "StartTime": st, "EndTime": en, "EventName": name, "VenueName": venue,
            "VenueAddress": addr, "VenueDetails": room, "AgeGroup": "Preschoolers", "CourseBarcodeNumber": no,
            "URL": f"https://examplecitycity.perfectmind.com/x?courseId=id-{no}", "ID": f"id-{no}"}


def weekly(no, first, n, st, en, name, skip=(), **kw):
    d0 = date.fromisoformat(first)
    return [item(no, (d0 + timedelta(weeks=i)).isoformat(), st, en, name, **kw) for i in range(n)
            if (d0 + timedelta(weeks=i)).isoformat() not in skip]


PHONICS = weekly("00100001", "2027-01-11", 9, "15:45", "16:30", "123, ABC'S - PHONICS AND MATH - PRESCHOOLERS", skip=("2027-02-15",))
CANTO = weekly("00571659", "2027-01-09", 10, "14:30", "15:30", "CANTONESE FUN FOR PRESCHOOLERS - PRESCHOOLERS", skip=("2027-02-13",),
               venue="City Centre Community Centre", room="Multipurpose Room 3", addr="5900 Civic Blvd, Example City, V0X 1A1")
HIP = weekly("00100002", "2027-01-12", 8, "16:00", "16:45", "HIP HOP - PRESCHOOLERS", skip=("2027-02-16",))


class Exec:
    """Fake executor: the same request_id replays the last result (different params -> the executor's "已用于另一个请求" reuse marker); fail = {capability: status},
    once = {capability: status} (first time only). calls records only real executions."""

    def __init__(self, fail=None, once=None):
        self.seen, self.calls, self.fail, self.once = {}, [], dict(fail or {}), dict(once or {})

    def __call__(self, cap, params, rid):
        if rid in self.seen:
            c, p, s, m = self.seen[rid]
            return (s, m) if (c, p) == (cap, json.loads(json.dumps(params))) else ("rejected", "request_id 已用于另一个请求")
        s = self.once.pop(cap, None) or self.fail.get(cap, "succeeded")
        m = "ok" if s == "succeeded" else "calendar_write: force_new boom"
        self.seen[rid] = (cap, json.loads(json.dumps(params)), s, m)
        self.calls.append((cap, params, rid))
        return s, m

    def caps(self, start=0):
        return [c for c, _, _ in self.calls[start:]]


class Push:
    def __init__(self, status="succeeded"):
        self.got, self.status = [], status

    def __call__(self, title, body, rid):
        self.got.append((title, body, rid))
        return self.status


class World:
    """Run after run: executor / calendar / push persist across runs (like the real thing)."""

    def __init__(self, payload=None, *, cal=None, fail=None, pw="d1"):
        self.st, self.payload, self.cal, self.pw = {}, payload, cal or {}, pw
        self.ex, self.push, self.alert = Exec(fail), Push(), Push()
        self.fetches, self.agent_calls, self.pages, self.saves = 0, [], {}, 0
        self.saved_pending: list[list[str]] = []           # titles in the outbox at each state save
        self.agent_out = None

    def fetch(self, st):
        self.fetches += 1
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload

    def agent(self, raw, today):
        self.agent_calls.append(raw)
        return self.agent_out

    def digest(self):
        return self.pw() if callable(self.pw) else self.pw

    def run(self, now=NOW, *, force=True, real=True, gate=None):
        def save():
            self.saves += 1
            self.saved_pending.append([m["title"] for m in self.st.get("pending") or []])
        return W.run(self.st, now=now, real=real, force=force, fetch=self.fetch, execute=self.ex,
                     lookup=lambda d: list(self.cal.get(d.isoformat(), [])), push=self.push, alert=self.alert,
                     spot_fetch=lambda eid: self.pages[eid], pw_digest=self.digest, agent=self.agent, save=save,
                     log=lambda *a: None, gate=gate)


def plain(body, family=True):
    return plainout.problem(body, family=family)


@pytest.mark.parametrize("category", [W.CATEGORY, W.OPS_CATEGORY])
def test_pusher_leaves_course_recipient_to_category(monkeypatch, category):
    # Red if: course notices are sent to Alex privately, or login failures miss Alex's system-bot DM.
    from gideon import notifycat, notifyclient

    cats = notifycat.load().categories
    observed = []

    def push(title, body, cat, rid, **kw):
        observed.append((cats[cat], kw.get("to", "")))
        return "succeeded"

    monkeypatch.setattr(notifyclient, "push", push)
    assert W.pusher(True, category)("课程", "正文", "myr-test") == "succeeded"
    [(route, to)] = observed
    if category == W.CATEGORY:
        assert (route.bot, route.channel, to) == ("elsa", "feishu", "")
    else:
        assert (route.bot, route.feishu_to, to) == ("system", "dm", "alex")


def test_first_run_creates_then_identical_run_is_silent():
    # Regression: re-run creates duplicates / "new enrolment" pushed every run / push body fails the plain-language gate / calendar written before the ledger is saved
    w = World(PHONICS + CANTO + HIP)
    assert w.run() == 0
    assert w.ex.caps().count("calendar.create_recurring") == 3
    assert w.ex.caps().count("calendar.cancel_occurrence") == 3
    [(title, body, rid)] = w.push.got
    assert title == "社区课新报名已进日历" and body.startswith("结论:3 门新报名的社区课已在家庭出行日历里")
    assert body.count("已加进家庭出行日历") == 3 and plain(body) is None
    assert {r["mode"] for r in w.st["cal"].values()} == {"own"} and w.alert.got == [] and w.saves >= 2
    n = len(w.ex.calls)
    assert w.run(NOW + timedelta(hours=5)) == 0
    assert len(w.ex.calls) == n and len(w.push.got) == 1


def test_messages_are_queued_before_state_is_saved():
    # Regression: "course snapshot / already told" saved while the message is only in memory -> lost forever if the process exits before pushing
    w = World(PHONICS)
    w.run()
    assert "社区课新报名已进日历" in w.saved_pending[-1]


def test_time_change_rebuilds_series_and_deletes_old():
    # Regression: time change pushed but calendar not changed / new series without force_new (blocked by near-name dedupe) / old series not deleted (two entries)
    w = World(PHONICS)
    w.run()
    old = dict(w.st["cal"]["00100001"])
    w.payload = [dict(i, StartTime="16:00", EndTime="16:45") for i in PHONICS]
    n = len(w.ex.calls)
    w.run(NOW + timedelta(hours=5))
    new_calls = w.ex.calls[n:]
    caps = [c for c, _, _ in new_calls]
    assert caps[0] == "calendar.create_recurring" and caps[-1] == "calendar.delete_series"   # old series deleted only after the new series' follow-up steps are written
    assert "calendar.cancel_occurrence" in caps
    assert new_calls[0][1]["force_new"] is True and new_calls[0][1]["start"] == "16:00"
    assert new_calls[-1][1] == {"uid": old["uid"], "title": old["title"]}
    rec = w.st["cal"]["00100001"]
    assert rec["rid"] != old["rid"] and rec["gen"] == 1 and not rec["old"]
    title, body, _ = w.push.got[-1]
    assert title == "社区课有变动" and "改时间" in body and "日历已改" in body and "日历已跟上" in body and plain(body) is None


def test_changed_back_uses_new_generation_not_deleted_series():
    # Regression: A -> B -> A reuses A's deleted series id (executor replays the old receipt, nothing in the calendar)
    w = World(PHONICS)
    w.run()
    first = w.st["cal"]["00100001"]["rid"]
    w.payload = [dict(i, VenueDetails="Gym") for i in PHONICS]
    w.run(NOW + timedelta(hours=5))
    w.payload = PHONICS
    n = len(w.ex.calls)
    w.run(NOW + timedelta(hours=11))
    creates = [r for c, _, r in w.ex.calls[n:] if c == "calendar.create_recurring"]
    assert len(creates) == 1 and creates[0] != first and creates[0].endswith("-v2")


def test_old_series_delete_failure_is_retried_next_round():
    # Regression: failed old-series deletion forgotten (two entries forever) / "calendar caught up" said while not clean
    w = World(PHONICS)
    w.run()
    w.payload = [dict(i, VenueDetails="Studio 2") for i in PHONICS]
    w.ex.fail["calendar.delete_series"] = "failed"
    w.run(NOW + timedelta(hours=5))
    assert w.st["cal"]["00100001"]["old"]
    assert "日历已跟上" not in w.push.got[-1][1] and "日历这轮还没写上" in w.push.got[-1][1]
    w.ex.fail.clear()
    w.run(NOW + timedelta(hours=10))
    dels = [r for c, _, r in w.ex.calls if c == "calendar.delete_series"]
    assert len(dels) == 2 and dels[1] == dels[0] + "-r1"
    assert not w.st["cal"]["00100001"]["old"]


def test_retry_success_records_the_uid_actually_created():
    # Regression: created only at -r1 but the base UID recorded (notes / cancel / delete point to a missing event)
    w = World(PHONICS)
    w.ex.once["calendar.create_recurring"] = "failed"
    w.run()
    assert "00100001" not in w.st["cal"]
    w.run(NOW + timedelta(hours=5))
    rec = w.st["cal"]["00100001"]
    assert rec["uid"].endswith("-r1") and rec["uid"] == "gideon-" + rec["rid"] + "-r1"
    follow = [p for c, p, _ in w.ex.calls if c in ("calendar.update_event", "calendar.cancel_occurrence")]
    assert follow and {p["uid"] for p in follow} == {rec["uid"]}


def test_course_dropped_before_start_deletes_series():
    # Regression: unenrolled / cancelled but the calendar entry kept / not reported
    w = World(PHONICS + CANTO)
    w.run()
    uid = w.st["cal"]["00571659"]["uid"]
    w.payload = PHONICS
    w.run(NOW + timedelta(hours=5))
    assert ("calendar.delete_series", {"uid": uid, "title": "Mia Cantonese Fun for Preschoolers"}) in [(c, p) for c, p, _ in w.ex.calls]
    assert "00571659" not in w.st["cal"]
    body = w.push.got[-1][1]
    assert "取消了:Mia Cantonese" in body and "日历里已去掉" in body and plain(body) is None


def test_course_dropped_midway_cancels_only_future_sessions():
    # Regression: unenrolled halfway and the whole series (including past sessions) deleted / one empty read treated as all dropped
    w = World(CANTO)
    w.run()
    w.payload = []
    mid = datetime(2027, 2, 1, 13, 5, tzinfo=TZ)
    n = len(w.ex.calls)
    w.run(mid)
    assert len(w.ex.calls) == n and "00571659" in w.st["cal"]            # first empty read: do nothing yet
    w.run(mid + timedelta(days=1), force=False)
    got = w.ex.calls[n:]
    assert {c for c, _, _ in got} == {"calendar.cancel_occurrence"}
    assert sorted(p["occurrence"][:10] for _, p, _ in got) == ["2027-02-06", "2027-02-20", "2027-02-27", "2027-03-06", "2027-03-13"]


def test_dropped_on_first_day_evening_keeps_todays_class():
    # Regression: unenrolling on the evening of the first session takes the "delete whole entry" path (the past session vanishes)
    w = World(PHONICS)
    w.run()
    w.payload = PHONICS[1:2]                               # only one row left, under another course number; the original course disappears from the API
    w.payload = [dict(PHONICS[1], CourseBarcodeNumber="00999999")]
    evening = datetime(2027, 1, 11, 18, 0, tzinfo=TZ)
    n = len(w.ex.calls)
    w.run(evening)
    gone = [(c, p) for c, p, _ in w.ex.calls[n:] if p.get("uid") == w.st.get("cal", {}).get("00100001", {}).get("uid")
            or c == "calendar.delete_series"]
    assert "calendar.delete_series" not in [c for c, _ in gone]
    cancels = [p["occurrence"][:10] for c, p, _ in w.ex.calls[n:] if c == "calendar.cancel_occurrence"]
    assert "2027-01-11" not in cancels and "2027-01-18" in cancels


def test_single_session_course_dropped_after_it_began_stays():
    # Regression: a single-session course disappearing after it happened also deletes the calendar entry (that day's session vanishes)
    one = [item("00577777", "2027-01-16", "10:00", "11:00", "WINTER CRAFT - PRESCHOOLERS")]
    other = HIP                                            # another course still running: this run is not "everything vanished"
    for at, deleted in ((datetime(2027, 1, 16, 12, 0, tzinfo=TZ), False), (datetime(2027, 1, 15, 12, 0, tzinfo=TZ), True)):
        w = World(one + other)
        w.run()
        uid = w.st["cal"]["00577777"]["uid"]
        w.payload = other
        n = len(w.ex.calls)
        w.run(at)
        got = [(c, p) for c, p, _ in w.ex.calls[n:] if p.get("uid") == uid]
        assert got == ([("calendar.delete_event", {"uid": uid})] if deleted else []), at


def test_course_back_after_its_series_was_deleted_is_rebuilt():
    # Regression: main deleted on unenrol but extras not, course returns and the series is assumed present (regular sessions missing) / deleting the already-deleted main forever
    mk = item("00100001", "2027-01-13", "15:45", "16:30", PHONICS[0]["EventName"])
    w = World(PHONICS + [mk] + HIP)
    w.run()
    rec = dict(w.st["cal"]["00100001"])
    assert rec["extra"]
    w.ex.once["calendar.delete_event"] = "failed"
    w.payload = HIP
    w.run(NOW + timedelta(hours=5))
    assert w.st["cal"]["00100001"]["main_gone"] is True
    w.payload = PHONICS + [mk] + HIP
    n = len(w.ex.calls)
    w.run(NOW + timedelta(hours=11))
    got = [(c, p.get("uid")) for c, p, _ in w.ex.calls[n:]]
    assert "calendar.create_recurring" in [c for c, _ in got] and ("calendar.delete_series", rec["uid"]) not in got
    now_rec = w.st["cal"]["00100001"]
    assert now_rec["uid"] != rec["uid"] and not now_rec.get("main_gone") and not now_rec["old"]
    [(xuid, key)] = [(u, k) for k, u in rec["extra"].items()]
    assert ("calendar.delete_event", {"uid": xuid, "start": f"{key}:00"}) in [(c, p) for c, p, _ in w.ex.calls[n:]]


def test_old_series_kept_until_new_series_steps_are_written():
    # Regression: old series deleted before the new series' cancellation is written -> an extra non-existent session that week (the old one was right)
    w = World(PHONICS)
    w.run()
    old = w.st["cal"]["00100001"]["uid"]
    w.payload = [dict(i, StartTime="16:00", EndTime="16:45") for i in PHONICS]
    w.ex.once["calendar.cancel_occurrence"] = "failed"
    n = len(w.ex.calls)
    w.run(NOW + timedelta(hours=5))
    assert "calendar.delete_series" not in w.ex.caps(n)
    w.run(NOW + timedelta(hours=11))
    assert ("calendar.delete_series", old) in [(c, p.get("uid")) for c, p, _ in w.ex.calls[n:]]
    assert not w.st["cal"]["00100001"]["old"]


def test_midterm_signup_keeps_backfilling_past_steps_until_written():
    # Regression: mid-term enrolment, the past cancellation fails in the creating run, later runs skip it as "today onward only" -> calendar has an extra session forever
    mid = datetime(2027, 2, 20, 8, 5, tzinfo=TZ)
    w = World(CANTO)
    w.ex.once["calendar.cancel_occurrence"] = "failed"
    w.run(mid)
    w.run(mid.replace(hour=13))
    occ = [p["occurrence"][:10] for c, p, _ in w.ex.calls if c == "calendar.cancel_occurrence"]
    assert occ.count("2027-02-13") == 2 and "backfill" not in w.st["cal"]["00571659"]


def test_makeup_moved_but_new_one_not_created_keeps_old():
    # Regression: extra session's start time changed, new creation failed but the old one deleted anyway (session vanishes)
    name = PHONICS[0]["EventName"]
    w = World(PHONICS + [item("00100001", "2027-02-17", "15:45", "16:30", name)])
    w.run()
    w.payload = PHONICS + [item("00100001", "2027-02-17", "17:00", "17:45", name)]
    w.ex.once["calendar.create_event"] = "failed"
    n = len(w.ex.calls)
    w.run(NOW + timedelta(hours=5))
    assert "calendar.delete_event" not in w.ex.caps(n)
    w.run(NOW + timedelta(hours=11))
    assert w.ex.caps(n).count("calendar.delete_event") == 1 and list(w.st["cal"]["00100001"]["extra"]) == ["2027-02-17T17:00"]


@pytest.mark.parametrize("status", ["unknown", "running"])
def test_old_series_kept_when_new_series_step_unconfirmed(status):
    # Regression: a new-series step with unknown result (maybe not written) still deletes the old series (the only confirmed event gone)
    w = World(PHONICS)
    w.run()
    w.payload = [dict(i, StartTime="16:00", EndTime="16:45") for i in PHONICS]
    w.ex.once["calendar.cancel_occurrence"] = status
    n = len(w.ex.calls)
    for h in (5, 11):
        w.run(NOW + timedelta(hours=h))
    assert "calendar.delete_series" not in w.ex.caps(n) and w.st["cal"]["00100001"]["old"]


def test_main_gone_then_time_passes_only_deletes_remaining_makeups():
    # Regression: main deleted, extras remain; after the first session time, cancelling occurrences on a non-existent series (fails forever)
    mk = item("00100001", "2027-01-13", "15:45", "16:30", PHONICS[0]["EventName"])
    w = World(PHONICS + [mk] + HIP)
    w.run()
    w.ex.once["calendar.delete_event"] = "failed"
    w.payload = HIP
    w.run(NOW + timedelta(hours=5))
    n = len(w.ex.calls)
    w.run(datetime(2027, 1, 20, 8, 5, tzinfo=TZ))
    assert w.ex.caps(n) == ["calendar.delete_event"] and "00100001" not in w.st["cal"]
    assert w.ex.calls[n][1]["start"] == "2027-01-13T15:45:00"


def test_retry_count_survives_course_briefly_missing():
    # Regression: retry ledger dropped when the course temporarily leaves the API; on return three old failed receipts replay and it gives up without a fresh try
    w = World(PHONICS, fail={"calendar.create_recurring": "failed"})
    w.run()
    w.run(NOW + timedelta(hours=5))
    w.ex.fail = {}
    w.payload = HIP
    w.run(NOW + timedelta(hours=11))
    w.payload = PHONICS + HIP
    w.run(NOW + timedelta(hours=24))
    assert w.st["cal"]["00100001"]["mode"] == "own"


def test_needs_clarification_counts_as_failure_and_is_told_once():
    # Regression: executor returns needs_clarification, neither retried nor reported (course never reaches the calendar)
    w = World(PHONICS, fail={"calendar.create_recurring": "needs_clarification"})
    for i in range(5):
        w.run(NOW + timedelta(hours=5 * i))
    rids = [r for c, _, r in w.ex.calls if c == "calendar.create_recurring"]
    assert len(rids) == W.RETRY_MAX
    assert len([b for _, b, _ in w.push.got if "试了 3 次没写成" in b]) == 1


def test_empty_reads_require_the_next_daily_slot():
    # Red if: two forced empty reads in the same slot / a stale empty-read marker can trigger mass withdrawal; confirmation still counted on a three-day basis (the next day's slot always "too early");
    # the old 24-hour limit makes the next slot unable to confirm.
    w = World(PHONICS)
    w.run()
    w.payload = []
    n = len(w.ex.calls)
    w.run(NOW + timedelta(minutes=5))
    w.run(NOW + timedelta(minutes=10))
    assert len(w.ex.calls) == n
    w.st["empty_seen"] = (NOW - timedelta(days=2)).timestamp()     # two slots apart: record anew, not a confirmation
    w.run(NOW + timedelta(hours=5))
    assert len(w.ex.calls) == n and w.st["empty_seen"] == (NOW + timedelta(hours=5)).timestamp()
    w.run(NOW + timedelta(hours=11))
    assert len(w.ex.calls) == n
    w.run(NOW + timedelta(days=1, hours=5, minutes=5), force=False)
    assert "calendar.delete_series" in w.ex.caps(n) and "empty_seen" not in w.st
    early = World(PHONICS)                                          # forced read before the next day's opening: not yet the next slot
    early.run()
    early.payload = []
    n = len(early.ex.calls)
    early.run(NOW + timedelta(hours=5))
    early.run(NOW + timedelta(days=1))
    assert len(early.ex.calls) == n


def test_finished_course_leaving_does_nothing():
    # Regression: finished course leaving the API -> calendar deleted / "cancelled" reported
    w = World(CANTO)
    w.run()
    w.payload = []
    n, m = len(w.ex.calls), len(w.push.got)
    w.run(datetime(2027, 3, 20, 8, 5, tzinfo=TZ))
    assert len(w.ex.calls) == n and len(w.push.got) == m and w.st["cal"] == {}


def own_event(c, day, **kw):
    st, en = c.hours
    e = {"uid": "alex-made-1", "summary": c.title, "start": f"{day}T{st}:00-08:00", "end": f"{day}T{en}:00-08:00",
         "location": c.location}
    e.update(kw)
    return e


def series_days_of(c, **kw):
    """What a real series looks like on the calendar: one entry on every session day (expanded recurrence)."""
    return {s.day: [own_event(c, s.day, recurrence_id=s.day.replace("-", "") + "T154500", **kw)] for s in c.sessions}


def test_adopts_alex_series_holds_lookalike_and_rechecks():
    # Regression: whole course Alex added creates another entry / his near-match entry with a different time edited / unsure case reported every run / never created after he deletes it
    p = K.parse(PHONICS)[0]
    c = K.parse(CANTO)[0]
    cal = {**series_days_of(p), "2027-01-09": [own_event(c, "2027-01-09", uid="alex-made-2", start="2027-01-09T10:00:00-08:00",
                                                        end="2027-01-09T11:00:00-08:00")]}
    w = World(PHONICS + CANTO, cal=cal)
    w.run()
    assert w.ex.calls == []
    assert (w.st["cal"]["00100001"]["mode"], w.st["cal"]["00571659"]["mode"]) == ("adopted", "hold")
    title, body, _ = w.push.got[0]
    assert "日历里本来就有,没重复加" in body and "日历里有个像的,没动" in body and "已有「Mia Cantonese" in body
    assert "日历还有没弄好的" in body and plain(body) is None
    w.run(NOW + timedelta(hours=5))
    assert w.ex.calls == [] and len(w.push.got) == 1
    w.cal = {}                                             # Alex deleted both entries
    w.run(NOW + timedelta(hours=11))
    assert w.ex.caps().count("calendar.create_recurring") == 2


def test_all_day_placeholder_is_not_taken_as_the_class():
    # Regression: an all-day placeholder with the same name and place taken as this session (adopted / day skipped)
    p = K.parse(PHONICS)[0]
    allday = own_event(p, "2027-01-11", start="2027-01-11", end="2027-01-12", all_day=True)
    w = World(PHONICS, cal={"2027-01-11": [allday]})
    w.run()
    assert w.st["cal"]["00100001"]["mode"] == "hold" and w.ex.calls == []


def test_alex_added_the_earlier_session_of_a_two_session_day():
    # Regression: he added the earlier session that day (13:00), but the regular one was skipped by day (13:00 duplicated, 15:45 missing)
    name = PHONICS[0]["EventName"]
    items = PHONICS + [item("00100001", "2027-01-11", "13:00", "13:45", name)]
    p = K.parse(items)[0]
    w = World(items, cal={"2027-01-11": [own_event(p, "2027-01-11", start="2027-01-11T13:00:00-08:00",
                                                    end="2027-01-11T13:45:00-08:00")]})
    w.run()
    got = [(c, pp.get("occurrence") or pp.get("date")) for c, pp, _ in w.ex.calls]
    assert ("calendar.cancel_occurrence", "2027-01-11T15:45:00") not in got and ("calendar.create_event", "2027-01-11") not in got
    assert w.st["cal"]["00100001"]["covered"] == ["2027-01-11T13:00"]


def test_alex_series_ending_early_is_not_adopted():
    # Regression: whole course adopted after checking only the first day -> his series ends early, later weeks reported as "already in the calendar"
    p = K.parse(PHONICS)[0]
    w = World(PHONICS, cal={"2027-01-11": [own_event(p, "2027-01-11", recurrence_id="20270111T154500")]})
    w.run()
    assert w.st["cal"]["00100001"]["mode"] == "hold" and w.ex.calls == []
    assert "排不到最后一次" in w.push.got[0][1] and plain(w.push.got[0][1]) is None


def test_single_entry_by_alex_covers_only_that_day():
    # Regression: Alex added only the first session, the rest never reach the calendar / that day gets a duplicate
    p = K.parse(PHONICS)[0]
    w = World(PHONICS, cal={"2027-01-11": [own_event(p, "2027-01-11")]})
    w.run()
    calls = w.ex.calls
    assert calls[0][0] == "calendar.create_recurring" and calls[0][1]["force_new"] is True
    assert ("calendar.cancel_occurrence", "2027-01-11T15:45:00") in [(c, p_.get("occurrence")) for c, p_, _ in calls]


def test_own_series_found_in_calendar_after_state_loss_is_not_rebuilt():
    # Regression: state file lost -> series we created gets created again
    w = World(PHONICS)
    w.run()
    rec = w.st["cal"]["00100001"]
    p = K.parse(PHONICS)[0]
    w.cal = series_days_of(p, uid=rec["uid"])
    w.st = {}
    n = len(w.ex.calls)
    w.run(NOW + timedelta(hours=5))
    assert w.ex.calls[n:] == [] and w.st["cal"]["00100001"]["rid"] == rec["rid"]


@pytest.mark.parametrize("status", ["unknown", "running"])
def test_unknown_or_running_write_told_once_and_never_rerun(status):
    # Regression: unknown result rewritten with a new id (possibly two entries) / reported every run / a crash-left "running" never reported
    w = World(PHONICS, fail={"calendar.create_recurring": status})
    w.run()
    body = w.push.got[0][1]
    assert "没读回确认" in body and "日历这轮还没写上" in body and plain(body) is None
    w.run(NOW + timedelta(hours=5))
    rids = [r for c, _, r in w.ex.calls if c == "calendar.create_recurring"]
    assert len(rids) == 1 and len(w.push.got) == 1


def test_failed_write_retries_with_new_id_then_gives_up_once():
    # Regression: failed replays the same id (always failed) / retries forever / gave up silently / raw message (parameter names) pushed
    w = World(PHONICS, fail={"calendar.create_recurring": "failed"})
    for i in range(5):
        w.run(NOW + timedelta(hours=5 * i))
    rids = [r for c, _, r in w.ex.calls if c == "calendar.create_recurring"]
    assert len(rids) == W.RETRY_MAX and rids[1:] == [rids[0] + "-r1", rids[0] + "-r2"]
    gave = [b for _, b, _ in w.push.got if "试了 3 次没写成" in b]
    assert len(gave) == 1 and "force_new" not in gave[0] and plain(gave[0]) is None


def test_dry_run_claims_nothing_and_keeps_no_calendar_state():
    # Regression: dry-run still says "added to the calendar" / unwritten steps recorded as written (never written on a real run)
    w = World(PHONICS, fail={c: "dry-run" for c in ("calendar.create_recurring", "calendar.update_event", "calendar.cancel_occurrence")})
    w.run(real=False)
    body = w.push.got[0][1]
    assert "已加进" not in body and "已在家庭出行日历里" not in body and "日历这轮还没写上" in body
    assert w.st["cal"] == {} and w.ex.caps() == ["calendar.create_recurring"]


def test_login_once_a_day_even_after_failure():
    # Red if: still every three days / re-login the same day after failure (backoff opens the slot early) / two logins per slot / alert on every failure / next slot lost after recovery.
    w = World(L.LoginError("HTTP 503", "http"))
    t0 = NOW.replace(hour=13, minute=0)
    assert w.run(t0, force=False) == 1 and w.fetches == 1 and w.alert.got == [] and w.saves >= 1
    assert w.st["login"]["retry_at"] == (t0 + timedelta(minutes=15)).timestamp()
    first_due = t0 + timedelta(days=1)
    assert w.st["login"]["next_at"] == first_due.timestamp()
    for now in (t0 + timedelta(minutes=16), t0 + timedelta(hours=6), first_due - timedelta(minutes=1)):
        w.run(now, force=False)
    assert w.fetches == 1
    w.run(first_due, force=False)
    assert w.fetches == 2 and len(w.alert.got) == 1
    assert w.st["login"]["retry_at"] == (first_due + timedelta(minutes=30)).timestamp()
    title, body, _ = w.alert.got[0]
    assert "连续 2 次没登上" in body and "细节:http:HTTP 503" in body and plain(body, False) is None
    w.run(first_due + timedelta(days=1), force=False)
    assert w.fetches == 3 and len(w.alert.got) == 1             # no alert on the 3rd failure
    w.payload = PHONICS
    recovery = first_due + timedelta(days=2)
    w.run(recovery, force=False)
    assert w.fetches == 4 and "又能登上了" in w.alert.got[-1][1]
    assert "retry_at" not in w.st["login"]
    w.run(recovery + timedelta(hours=6), force=False)
    w.run(recovery + timedelta(days=1, minutes=-1), force=False)
    assert w.fetches == 4
    w.run(recovery + timedelta(days=1, minutes=10), force=False)     # the actual 13:10 run
    assert w.fetches == 5 and w.st["login"]["next_at"] == (recovery + timedelta(days=2)).timestamp()


@pytest.mark.parametrize("deployed, due", [
    ((0, 20, 0), 1),      # deployed the evening of the login -> next day 13:00
    ((1, 6, 0), 1),       # before the next day's opening -> 13:00 that day
    ((1, 13, 10), 2),     # that day's opening passed -> the next 13:00 (never log in at another hour right after deploy)
    ((2, 6, 0), 2),       # old three days not over -> 13:00 that day
    ((2, 20, 0), 3),
])
def test_three_day_schedule_is_pulled_in_to_the_next_daily_slot(deployed, due):
    # Red if: after deploy it still waits out the old three days / logs in at another hour once the slot is pulled in / the pulled-in slot keeps moving every run (never logs in) / not persisted.
    day = NOW.replace(hour=13, minute=0)
    at = lambda d, h, m: (day + timedelta(days=d)).replace(hour=h, minute=m)
    w = World(PHONICS)
    w.st["login"] = {"ok_at": at(0, 13, 10).timestamp(), "attempt_at": at(0, 13, 10).timestamp(),
                     "next_at": at(3, 13, 0).timestamp()}
    w.run(at(*deployed), force=False)
    assert w.fetches == 0 and w.saves >= 1
    assert w.st["login"]["next_at"] == at(due, 13, 0).timestamp()
    w.run(at(due, 12, 55), force=False)
    assert w.fetches == 0
    w.run(at(due, 13, 10), force=False)
    assert w.fetches == 1 and w.st["login"]["next_at"] == at(due + 1, 13, 0).timestamp()


def test_early_forced_login_is_not_repeated_at_the_same_day_slot():
    # Red if: pulling in the old slot ignores the day a code was last sent -> after a manual pre-slot check, another OTP at 13:10 that day.
    day = NOW.replace(hour=13, minute=0)
    w = World(PHONICS)
    w.run(day.replace(hour=8))
    w.run(day.replace(hour=9), force=False)
    w.run(day.replace(minute=10), force=False)
    assert w.fetches == 1 and w.st["login"]["next_at"] == (day + timedelta(days=1)).timestamp()


def test_legacy_login_state_uses_last_success_for_first_daily_slot():
    # Red if: after deploy the old 8/13/19 ledger sends a code right away; a new ledger without history sends one in the small hours.
    t0 = NOW.replace(hour=13, minute=0)
    w = World(PHONICS)
    w.run(t0 - timedelta(minutes=1), force=False)
    assert w.fetches == 0
    w.st["login"] = {"ok_at": (t0 + timedelta(hours=6)).timestamp()}
    w.run(t0 + timedelta(hours=7), force=False)
    w.run(t0 + timedelta(days=1, minutes=-1), force=False)
    assert w.fetches == 0
    w.run(t0 + timedelta(days=1), force=False)
    assert w.fetches == 1


def test_login_slot_reserved_before_fetch():
    # Red if: the process is killed after submitting the password and sending a code, and the next cron run triggers another.
    w = World(PHONICS)
    t0 = NOW.replace(hour=13)

    def interrupted(st):
        assert w.saves > 0
        assert st["login"]["next_at"] == (t0.replace(minute=0) + timedelta(days=1)).timestamp()
        raise SystemExit

    w.fetch = interrupted
    with pytest.raises(SystemExit):
        w.run(t0, force=False)
    assert w.run(t0 + timedelta(minutes=15), force=False) == 0


def test_password_rejected_stops_login_until_secret_changes_even_with_force():
    # Regression: rejected password retried per slot (lockout) / --force bypasses it / not recovering after the password changes / alert every run
    w = World(L.LoginError("Login failure", "password"), pw="sha-old")
    w.run(NOW.replace(hour=13), force=False)
    assert w.fetches == 1 and len(w.alert.got) == 1
    body = w.alert.got[0][1]
    assert "密码被拒" in body and "秘密表" in body and plain(body, False) is None
    for h in (5, 11, 24, 30):
        w.run(NOW + timedelta(hours=h), force=False)
    w.run(NOW + timedelta(hours=31), force=True)
    assert w.fetches == 1 and len(w.alert.got) == 1
    w.pw = ""                                                   # sha unreadable: no login either
    w.run(NOW + timedelta(hours=35), force=False)
    assert w.fetches == 1
    w.pw, w.payload = "sha-new", PHONICS
    w.run(NOW + timedelta(days=3, hours=5), force=False)
    assert w.fetches == 2 and "又能登上了" in w.alert.got[-1][1]


def test_password_changed_during_login_is_not_blocked():
    # Regression: sha read after login, a password changed mid-login recorded as bad, logins stop forever
    seq = iter(["sha-old", "sha-new", "sha-new", "sha-new"])
    w = World(L.LoginError("Login failure", "password"), pw=lambda: next(seq))
    w.run(NOW.replace(hour=13), force=False)
    assert w.st["login"]["bad_pw"] == "sha-old"
    w.payload = PHONICS
    w.run(NOW + timedelta(days=3, hours=5), force=False)
    assert w.fetches == 2


def test_rejected_password_recorded_as_the_one_actually_sent():
    # Regression: sha re-read before login, changed before submission -> the never-submitted one recorded as bad; with sha unreadable --force immediately resubmits the rejected password
    w = World(L.LoginError("Login failure", "password"), pw="sha-table")
    plain_fetch = w.fetch

    def fetch(st):
        st.setdefault("login", {})["tried_pw"] = "sha-sent"
        return plain_fetch(st)
    w.fetch = fetch
    w.run(NOW.replace(hour=13), force=False)
    assert w.st["login"]["bad_pw"] == "sha-sent" and "tried_pw" not in w.st["login"]
    w2 = World(L.LoginError("Login failure", "password"), pw="")
    w2.run(NOW.replace(hour=13), force=False)
    assert w2.st["login"]["bad_pw"] == "?"
    w2.pw, w2.payload = "sha-any", PHONICS
    w2.run(NOW + timedelta(hours=5), force=True)
    assert w2.fetches == 1
    w2.run(NOW + timedelta(hours=30), force=True)
    assert w2.fetches == 2 and "bad_pw" not in w2.st["login"]


def test_password_rejected_in_dev_session_is_told_by_next_round():
    # Regression: password rejected in a dev session (push dry-run, not sent), later cron runs only log "not logging in", Alex never learns
    w = World(PHONICS, pw="sha-a")
    w.st["login"] = {"bad_pw": "sha-a", "last_error": "password:rejected"}
    w.run(force=False)
    w.run(NOW + timedelta(hours=5), force=False)
    assert [t for t, _, _ in w.alert.got].count(W.ops_message("x")[0]) == 1 and w.fetches == 0
    assert "密码被拒" in w.alert.got[0][1]


def test_failed_push_retried_with_new_rid_then_dropped():
    # Regression: push failure drops the message / replays the same rid (always failed) / retries forever
    w = World(PHONICS)
    w.push.status = "failed"
    w.run()
    for h in (1, 2, 3):
        w.run(NOW + timedelta(minutes=15 * h), force=False)
    rids = [r for _, _, r in w.push.got]
    assert len(rids) == W.PUSH_TRIES and rids[1:] == [rids[0] + "-r1", rids[0] + "-r2"]
    assert w.st["pending"] == []


def test_same_text_on_another_day_is_a_new_push():
    # Regression: push id derived only from text: the same course reopening the same spots days later replays the first receipt and never sends
    w = World(PHONICS)
    w.st["spots"] = {EID: {"id": EID, "name": "HIP HOP - PRESCHOOLERS", "armed": True}}
    rooms = [spot_page(SpotsLeft=2, IsFull=False), spot_page(), spot_page(SpotsLeft=2, IsFull=False)]
    for i, pg in enumerate(rooms):
        w.pages[EID] = pg
        w.run(NOW + timedelta(days=2 * i), force=False)
    spot = [r for t, _, r in w.push.got if t == "社区课有空位了"]
    assert len(spot) == 2 and spot[0] != spot[1]


def test_stale_spot_push_is_not_retried_after_full_again():
    # Regression: "spot open" push not delivered, resent although the course is full again
    w = World(PHONICS)
    w.st["spots"] = {EID: {"id": EID, "name": "Hip Hop", "armed": True}}
    w.push.status = "failed"
    w.pages[EID] = spot_page(SpotsLeft=1, IsFull=False)
    w.run(force=False)
    w.push.status = "succeeded"
    w.pages[EID] = spot_page()
    w.run(NOW + timedelta(minutes=15), force=False)
    assert [t for t, _, _ in w.push.got if t == "社区课有空位了"] == ["社区课有空位了"]
    assert not [m for m in w.st["pending"] if m.get("spot")]


def test_spot_state_and_message_saved_before_push_without_login():
    # Regression: in non-login runs push first, save later -> process exits after pushing, next run re-pushes the same spot change
    w = World(PHONICS)
    w.st["spots"] = {EID: {"id": EID, "name": "Hip Hop", "armed": True}}
    w.st["login"] = {"ok_at": NOW.timestamp()}
    w.pages[EID] = spot_page(SpotsLeft=1, IsFull=False)
    w.run(force=False)
    assert w.fetches == 0 and "社区课有空位了" in w.saved_pending[-1]


def test_spot_push_held_while_page_unreadable():
    # Regression: "spot open" resent although the course page was unreadable this run (spots unknown)
    w = World(PHONICS)
    w.st["spots"] = {EID: {"id": EID, "name": "Hip Hop", "armed": True}}
    w.push.status = "failed"
    w.pages[EID] = spot_page(SpotsLeft=1, IsFull=False)
    w.run(force=False)
    w.push.status = "succeeded"
    w.pages[EID] = "<html>maintenance</html>"
    w.run(NOW + timedelta(minutes=15), force=False)
    assert [t for t, _, _ in w.push.got].count("社区课有空位了") == 1 and [m for m in w.st["pending"] if m.get("spot")]


def test_spot_alert_text_differs_each_time_it_opens():
    # Regression: the push capability dedupes same title + body within 24 h -> the second "spot open" after full-again is silently swallowed
    a = W.spot_message("有空位了:Hip Hop 还剩 1 个名额", "https://x", "09:15")
    b = W.spot_message("有空位了:Hip Hop 还剩 1 个名额", "https://x", "14:30")
    assert a[1] != b[1] and "14:30" in b[1] and plain(b[1]) is None


def test_unreadable_payload_asks_agent_once_redacted_and_pauses_calendar():
    # Regression: silent on an API format change (or courses treated as gone and calendar deleted) / model asked every run / child's name sent to a cloud model
    w = World(PHONICS)
    w.run()
    n = len(w.ex.calls)
    w.payload = {"items": [{"kid": "Mia Smith", "Course": "00100001", "When": "2027-01-11 15:45"}], "ClientName": "Mia Smith"}
    w.agent_out = ["123 ABC(课号 00100001):周一 15:45–16:30,2027-01-11 到 2027-03-08,Southside"]
    assert w.run(NOW + timedelta(hours=5)) == 1
    assert len(w.agent_calls) == 1 and len(w.ex.calls) == n
    assert "Mia" not in w.agent_calls[0] and "00100001" in w.agent_calls[0]
    elsa = [b for t, b, _ in w.push.got if t == "社区课数据格式变了"]
    assert len(elsa) == 1 and "agent 判读" in elsa[0] and "课号 00100001" in elsa[0] and plain(elsa[0]) is None
    assert "格式变了" in w.alert.got[-1][1] and plain(w.alert.got[-1][1], False) is None
    w.run(NOW + timedelta(hours=11))
    assert len(w.agent_calls) == 1


def test_wrapped_payload_is_unwrapped_without_agent():
    # Regression: an extra wrapper layer ({"data": [...]}) sent to the model
    w = World({"data": {"items": PHONICS}})
    assert w.run() == 0
    assert w.agent_calls == [] and w.ex.caps().count("calendar.create_recurring") == 1


def test_unwrap_takes_only_one_course_list():
    # Regression: after a format change, "history + current" lists -> first taken as all enrolments (calendar deleted) / {"data": []} always a format error (cannot recognise all-dropped)
    assert W.unwrap({"history": CANTO, "current": PHONICS}) == {"history": CANTO, "current": PHONICS}
    assert W.unwrap({"data": []}) == [] and W.unwrap({"data": {"items": PHONICS}, "errors": []}) == PHONICS
    assert W.unwrap({"data": [], "errors": []}) == {"data": [], "errors": []}
    w = World(PHONICS)
    w.run()
    n = len(w.ex.calls)
    w.payload = {"history": [dict(i, CourseBarcodeNumber="00111111") for i in CANTO], "current": PHONICS}
    assert w.run(NOW + timedelta(hours=5)) == 1 and len(w.ex.calls) == n and len(w.agent_calls) == 1


def test_unwrap_refuses_when_another_list_is_unreadable():
    # Regression: current enrolments in a new format unrecognised while the history list is recognised -> history taken as all enrolments, ongoing courses deleted two runs later
    odd = {"current": [{"Course": "00100001", "When": "2027-01-11 15:45"}], "history": PHONICS}
    assert W.unwrap(odd) == odd


def test_redact_drops_contact_keys_keeps_venue():
    text = W.redact([{"CellNumber": "604-555-0100", "HomeAddress": "1 Secret Rd", "Notes": "call mom", "VenueAddress": "9020 Maple Rd",
                      "EventName": "HIP HOP"}], [])
    assert "604-555" not in text and "Secret" not in text and "mom" not in text and "9020 Maple Rd" in text


def test_redact_uses_family_registry_even_without_snapshot():
    # Regression: first run / state lost, no old snapshot, child's name under keys like "kid" sent verbatim to a cloud model
    assert "Mia" in W.family_names()
    text = W.redact({"items": [{"kid": "Mia Smith", "note": "Mia likes it", "EventName": "HIP HOP"}]},
                    W.known_names({}, family=lambda: {"Mia"}))
    assert "Mia" not in text and "Smith" not in text and "HIP HOP" in text


def test_redact_drops_people_keeps_course():
    text = W.redact([{"ClientName": "Mia Smith", "EventName": "HIP HOP", "Note": "Mia's class", "Email": "p@example.org",
                      "x": "write to p@example.org"}], ["Mia", "Smith"])
    assert "Mia" not in text and "Smith" not in text and "p@example.org" not in text and "HIP HOP" in text


def test_agent_lines_only_keeps_courses_backed_by_raw():
    # Regression: model-invented course numbers / dates accepted / fields from two courses stitched into one
    raw = json.dumps({"a": "00100001 123 2027-01-11 15:45"}) + " " * 4000 + json.dumps({"b": "00571659 2027-01-09 14:30 Gym"})
    good = {"no": "00100001", "name": "123", "start": "15:45", "end": "16:30", "first": "2027-01-11", "venue": "Gym"}
    line = W.agent_lines({"courses": [good]}, raw)[0]
    assert line.startswith("123(课号 00100001)") and "Gym" not in line and "16:30" not in line
    for bad in (dict(good, no="00999999"), dict(good, first="2027-01-18"), dict(good, start="9am"), dict(good, first="2027-01-09")):
        assert W.agent_lines({"courses": [bad]}, raw) is None
    assert W.agent_lines({"courses": [good]}, raw, date(2027, 1, 10)) and W.agent_lines({"courses": [good]}, raw, date(2027, 1, 12)) is None
    assert "周一 15:45" in W.agent_lines({"courses": [dict(good, weekday="周五")]}, raw)[0]   # weekday computed from the date, never taken from the model
    assert W.agent_lines({"x": 1}, raw) is None


def spot_page(**kw):
    o = {"CourseId": "00100002", "EventId": EID, "EventName": "HIP HOP - PRESCHOOLERS", "SpotsLeft": 0, "IsFull": True,
         "IsRegistrationClosed": False, "RegistrationEndDateUtc": "2027-03-01T08:00:00Z", "EndDateWithOffset": "2027-03-09T16:45:00-08:00",
         "EventTimeDescription": "Tue 04:00 PM - 04:45 PM"}
    o.update(kw)
    return f"<script>BookMe4.init({json.dumps(o)});</script>"


def test_spot_subscription_add_alert_once_remove():
    # Regression: subscription without first reading the course page / no alert or alert every run when open / unsubscribe by course number not recognised
    st = {}
    url = f"https://examplecitycity.perfectmind.com/Customers/BookMe4LandingPages/CoursesLandingPage?courseId={EID}"
    ok, text = W.spots_cmd(st, "add", url, fetch=lambda e: spot_page(), now=NOW.timestamp())
    assert ok and "已订:HIP HOP" in text and "现在是满的" in text
    assert W.spots_cmd(st, "add", url, fetch=lambda e: spot_page(), now=NOW.timestamp())[0] is False
    assert "HIP HOP" in W.spots_cmd(st, "list", "")[1]
    w = World(PHONICS)
    w.st = st
    w.pages[EID] = spot_page(SpotsLeft=2, IsFull=False)
    w.run(force=False)
    w.run(NOW + timedelta(minutes=15), force=False)
    spot = [(t, b) for t, b, _ in w.push.got if t == "社区课有空位了"]
    assert len(spot) == 1 and "剩 2 个名额" in spot[0][1] and plain(spot[0][1]) is None
    assert spot[0][1].splitlines()[-1].startswith("细节:https://examplecitycity.perfectmind.com/")
    ok, text = W.spots_cmd(st, "remove", "00100002")
    assert ok and "已取消" in text and st["spots"] == {}


def test_spot_added_while_open_is_not_alerted_again():
    # Regression: open at subscription time (told then), next run with unchanged spots pushes another "spot open"
    st = {}
    ok, text = W.spots_cmd(st, "add", EID, fetch=lambda e: spot_page(SpotsLeft=2, IsFull=False), now=NOW.timestamp())
    assert ok and "现在就有 2 个名额" in text
    w = World(PHONICS)
    w.st = st
    w.pages[EID] = spot_page(SpotsLeft=2, IsFull=False)
    w.run(force=False)
    assert "社区课有空位了" not in [t for t, _, _ in w.push.got]


def test_spot_remove_by_number_after_event_id_changed():
    # Regression: course number now maps to a different EventId, unsubscribe by number says "not watching", old subscription keeps running
    st = {"spots": {EID: {"id": EID, "no": "00100002", "name": "HIP HOP"}},
          "courses": {"00100002": {"no": "00100002", "id": "11111111-2222-3333-4444-555555555555"}}}
    ok, text = W.spots_cmd(st, "remove", "00100002")
    assert ok and st["spots"] == {}


def test_spot_add_refuses_closed_or_unreadable_course():
    st = {}
    ok, text = W.spots_cmd(st, "add", EID, fetch=lambda e: spot_page(IsRegistrationClosed=True), now=NOW.timestamp())
    assert not ok and "报名已关闭" in text and st["spots"] == {}
    ok, _ = W.spots_cmd(st, "add", EID, fetch=lambda e: "<html></html>", now=NOW.timestamp())
    assert not ok and st["spots"] == {}


def test_spot_page_failures_alert_ops_once_with_detail():
    w = World(PHONICS)
    w.st["spots"] = {EID: {"id": EID, "name": "Hip Hop", "armed": True}}
    w.pages[EID] = "<html>maintenance</html>"
    for i in range(5):
        w.run(NOW + timedelta(minutes=15 * i), force=False)
    assert len(w.alert.got) == 1
    body = w.alert.got[0][1]
    assert "连续 3 次没读出名额" in body and body.splitlines()[-1].startswith("细节:课程页 https://") and plain(body, False) is None


def test_spots_command_reports_busy_lock(tmp_path, monkeypatch):
    # Regression: subscribe command did nothing while the watcher held the lock but exited 0 (caller thinks it subscribed)
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    (tmp_path / "mycity").mkdir()
    with open(tmp_path / "mycity" / "watch.lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert W.main(["spots", "list"]) == W.LOCK_BUSY


class Box:
    def __init__(self):
        self.trashed, self.closed = [], False

    def trash(self, ref):
        self.trashed.append(ref)
        return "moved"

    def close(self):
        self.closed = True


REF = O.Ref(box="INBOX", uidvalidity=7, uid=4242, mid="<otp-1@city.example>", subject="Verification code for MyCity login", at=1000.0)


def fake_mail(monkeypatch, box, wait=None):
    monkeypatch.setattr(W.O, "mailbox_user", lambda: "parent@example.org")
    monkeypatch.setattr(W.O, "connect", lambda user: box)
    monkeypatch.setattr(W.O, "wait_code", wait or (lambda b, since, used, log: ("123456", REF)))


def test_fetch_real_trashes_used_otp_after_code_accepted_even_if_reading_fails(monkeypatch):
    # Regression: OTP email not trashed when fetching courses fails / wrong email trashed / not recorded as used (old code reused next time)
    box = Box()
    fake_mail(monkeypatch, box)

    def boom(http, token, **kwargs):
        raise L.LoginError("activities 401", "api")
    monkeypatch.setattr(W.L, "activities", boom)

    def session(fn, *, user, password, otp, log):
        assert otp(1000.0) == "123456"
        return fn("http", "TOKEN")
    monkeypatch.setattr(W.L, "session", session)
    st = {}
    with pytest.raises(L.LoginError):
        W.fetch_real(st, log=lambda *a: None)
    assert box.trashed == [REF] and box.closed and st["last_trash"] == "moved"
    assert st["used_otp"] == [O.used_key(REF)]


def test_fetch_real_keeps_mail_when_code_rejected(monkeypatch):
    # Regression: OTP rejected (that email may not be an OTP email at all) yet still trashed
    box = Box()
    fake_mail(monkeypatch, box)

    def session(fn, *, user, password, otp, log):
        otp(1000.0)
        raise L.LoginError("OTP rejected", "otp")
    monkeypatch.setattr(W.L, "session", session)
    st = {}
    with pytest.raises(L.LoginError):
        W.fetch_real(st, log=lambda *a: None)
    assert box.trashed == [] and box.closed and st["last_trash"].startswith("kept") and st["used_otp"]


def test_fetch_real_without_otp_mail_trashes_nothing(monkeypatch):
    box = Box()

    def none(b, since, used, log):
        raise O.OtpError("no OTP email", "none")
    fake_mail(monkeypatch, box, none)

    def session(fn, *, user, password, otp, log):
        return otp(1000.0)
    monkeypatch.setattr(W.L, "session", session)
    with pytest.raises(O.OtpError):
        W.fetch_real({}, log=lambda *a: None)
    assert box.trashed == [] and box.closed


def test_unreadable_state_file_is_not_treated_as_empty(tmp_path, monkeypatch):
    # Regression: permission / I/O errors treated as corrupt, moved aside, run with an empty ledger (saving overwrites subscriptions, outbox, password stop)
    p = tmp_path / "state.json"
    W.save_state(p, {"login": {"bad_pw": "x"}})

    def boom(self, *a, **k):
        raise PermissionError("denied")
    monkeypatch.setattr(Path, "read_text", boom)
    with pytest.raises(OSError):
        W.load_state(p)
    monkeypatch.undo()
    assert W.load_state(p) == {"login": {"bad_pw": "x"}}


def test_state_file_private_and_corrupt_moved_aside(tmp_path):
    p = tmp_path / "mycity" / "state.json"
    W.save_state(p, {"a": 1})
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600 and W.load_state(p) == {"a": 1}
    p.write_text("{oops", encoding="utf-8")
    assert W.load_state(p) == {} and not p.exists() and list(p.parent.glob("state.json.bad-*"))


# ---------------------------------------------------------------- new enrolments are conflict-checked first

def _after_school(first="2027-01-04", weeks=12):
    """After school in the family calendar (a school-day time-range series, expanded): Mon Tue Wed Fri 15:00–17:30."""
    d0 = date.fromisoformat(first)
    out = []
    for i in range(weeks * 7):
        d = d0 + timedelta(days=i)
        if d.weekday() in (0, 1, 2, 4):
            out.append({"summary": "After school", "uid": "gideon-schoolday-after-2026",
                        "start": f"{d}T15:00:00-07:00", "end": f"{d}T17:30:00-07:00", "recurrence_id": f"{d}T15:00:00-07:00"})
    return out


@pytest.fixture
def clash_world(monkeypatch):
    import contextlib

    from gideon.adapters import flowgraph as FG
    from services.course_change import conflict as X
    cps = {}
    monkeypatch.setattr(X, "CHECKPOINTS", lambda flow=X.CLASH_FLOW: contextlib.nullcontext(cps.setdefault(flow, FG.memory_checkpointer())))
    evs = _after_school()

    class Lark:
        sent: list = []

        def send_card(self, to, card, key="", id_type=""):
            self.sent.append(card)
            return {"message_id": "om_%d" % len(self.sent)}
    lark = Lark()
    lark.sent = []
    h = X.ClashHooks(run_cap=lambda cap, p, rid: {"status": "succeeded"}, sys_fs=lark, target=("w", "union_id"),
                     patcher=lambda mid, card: True, today=NOW.date())
    deps = X.Deps(read_events=lambda s, n: [e for e in evs if s.isoformat() <= e["start"][:10] < (s + timedelta(days=n)).isoformat()],
                  peek=lambda ask: X.peek_card(h, ask), start_card=lambda b: X.start_card(h, b), conf={}, write=True)
    return (lambda new, today: X.gate(new, deps, today=today)), lark, h, X


def test_new_signup_clashing_after_school_is_held_and_asked(clash_world):
    # Red if: Phonics Mon 15:45 and Hip Hop Tue 16:00 clash with After school yet get created; no decision card DM'd; the push says "on the calendar";
    # the non-clashing one (Saturday Cantonese) gets blocked too; every rerun sends the card again
    gate, lark, _h, _X = clash_world
    w = World(PHONICS + CANTO + HIP)
    assert w.run(gate=gate) == 0
    made = [p["title"] for c, p, _ in w.ex.calls if c == "calendar.create_recurring"]
    assert len(made) == 1 and "CANTONESE" in made[0].upper()
    assert len(lark.sent) == 2 and all("After school" in str(c) for c in lark.sent)
    [(title, body, _rid)] = w.push.got
    assert "已进日历" not in title and body.count("撞了") >= 2 and "冲突卡" in body and "私信" not in body and plain(body) is None
    n = len(w.ex.calls)
    w.run(NOW + timedelta(hours=5), gate=gate)
    assert len(lark.sent) == 2 and len(w.ex.calls) == n


def test_keep_both_decision_lets_next_round_create(clash_world):
    # Red if: Alex chose "keep both" and it is still blocked next round / chose "don't add" and it got created
    gate, lark, h, X = clash_world
    w = World(PHONICS + HIP)
    w.run(gate=gate)
    for i, choice in enumerate(("keep", "skip")):
        v = next(a for el in lark.sent[i]["elements"] if el.get("tag") == "action" for a in el["actions"])["value"]
        _resp, job = X.handle_action({**v, "choice": choice}, is_owner=True, message_id="om_%d" % (i + 1), event_id=f"e{i}", hooks=h)
        job()
    w.run(NOW + timedelta(hours=5), gate=gate)
    made = [p["title"] for c, p, _ in w.ex.calls if c == "calendar.create_recurring"]
    assert len(made) == 1 and "PHONICS" in made[0].upper()             # first card is Phonics (keep both), second Hip Hop (don't add)
    assert "不加" in w.push.got[-1][1]


def test_gate_gets_this_courses_upcoming_sessions_and_unreadable_waits():
    # Red if: the slots handed to the conflict check are not every occurrence from today / calendar unreadable during the check yet created anyway (treated as no clash)
    w = World(PHONICS)
    calls = []

    def unreadable(new, today):
        calls.append(new)
        return {"verdict": "unreadable", "reason": "calendar unreadable"}
    w.run(gate=unreadable)
    assert calls[0]["slots"][0] == {"start": "2027-01-11T15:45:00", "end": "2027-01-11T16:30:00"} and len(calls[0]["slots"]) == 8
    assert "calendar.create_recurring" not in w.ex.caps()
    assert calls[0]["own_prefixes"] == ["gideon-myr-00100001-"]                # own series of any generation don't count as a clash


def test_card_not_sent_does_not_tell_alex_to_decide_on_card():
    # Red if: the conflict card was not sent (unsent) yet the push says "decide on the DM card" / created anyway
    w = World(PHONICS)
    w.run(gate=lambda new, today: {"verdict": "held", "unsent": True, "clashes": [{"old_title": "After school", "day": "2027-01-11"}]})
    assert "calendar.create_recurring" not in w.ex.caps() and not any("冲突卡" in b for _t, b, _r in w.push.got)


def test_alex_added_session_is_not_a_new_clash_slot():
    # Red if: the occurrence Alex added (covered, cancelled on the series) is also checked -> clashes with his own entry
    from datetime import date as _d
    c = K.parse(PHONICS)[0]
    full = W.new_course(c, _d(2026, 12, 17))
    less = W.new_course(c, _d(2026, 12, 17), covered=["2027-01-11T15:45"])
    assert len(less["slots"]) == len(full["slots"]) - 1 and all(not s["start"].startswith("2027-01-11") for s in less["slots"])


def test_clash_key_is_time_only_and_skip_is_remembered_past_prune():
    # Red if: a room / venue change alters identity and sends another card; the "don't add" thread cleared after two weeks, MyCity asks again / treats it as undecided
    import dataclasses
    c = K.parse(PHONICS)[0]
    moved = dataclasses.replace(c, sessions=[dataclasses.replace(s, room="Room 9", venue="Other Venue") for s in c.sessions])
    assert K.sig(moved) != K.sig(c)                                   # series signature changed (new generation), clash identity unchanged
    from datetime import date as _d
    assert W.new_course(c, _d(2026, 12, 17))["key"] == W.new_course(moved, _d(2026, 12, 17))["key"]
    calls = []

    def gate(new, today):                                            # first round: Alex chose not to add; then the thread is cleared and the choice unreadable
        calls.append(new)
        return {"verdict": "skip", "ask": "cx-1"} if len(calls) == 1 else {"verdict": "held", "unsent": True, "pruned": True}
    w = World(PHONICS)
    w.run(gate=gate)
    w.run(NOW + timedelta(hours=5), gate=gate)
    assert len(calls) == 1 and "calendar.create_recurring" not in w.ex.caps()


def test_keep_decision_remembered_and_same_hours_regeneration_not_gated():
    # Red if: the "add anyway / old one stops" thread cleared after two weeks -> later generations stuck forever; a course built before this feature that already clashed
    # gets blocked by the conflict check on a room-change replacement (no follow-up step runs)
    import dataclasses
    from datetime import date as _d
    c = K.parse(PHONICS)[0]
    st, seen = {}, []

    def gate(new, today):
        seen.append(new)
        return {"verdict": "clear", "ask": "cx-1"}
    assert W._clash(c, st, gate, _d(2026, 12, 17), 0.0) is None and st["clash_ok"]

    def boom(new, today):
        raise AssertionError("should not check again")
    assert W._clash(c, st, boom, _d(2026, 12, 17), 0.0) is None
    moved = dataclasses.replace(c, sessions=[dataclasses.replace(s, room="Room 9") for s in c.sessions])
    assert W._same_hours({"mode": "own", "course": c.snapshot()}, moved)
    later = dataclasses.replace(c, sessions=[dataclasses.replace(s, start="17:00", end="17:45") for s in c.sessions])
    assert not W._same_hours({"mode": "own", "course": c.snapshot()}, later)
    assert not W._same_hours({"mode": "own", "course": c.snapshot(), "main_gone": True}, moved)
