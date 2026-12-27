# -*- coding: utf-8 -*-
"""Calendar write capabilities end to end through the executor (idempotency, read-back, ETag conflicts, no alarms),
against an in-memory fake CalDAV server. Event titles and capability messages are Chinese by design."""
from __future__ import annotations

import base64
import json
import shlex
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from gideon import config as C
from gideon.connectors import calendar_write as W
from gideon.connectors import ics as I
from gideon.core.executor import Executor
from gideon.core.store import Store
from tests.conftest import FAKE_CALDAV_PW

# CalDAV password from the secret table replaced by a fake value (fixture in conftest)
pytestmark = pytest.mark.usefixtures("fake_caldav_pw")

VAN = ZoneInfo("America/Vancouver")
ROOT = Path(__file__).resolve().parents[1]
COL = W.collection_path()

PIANO = (
    "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Apple Inc.//iCloud//EN\r\n"
    "BEGIN:VTIMEZONE\r\nTZID:America/Vancouver\r\nEND:VTIMEZONE\r\n"
    "BEGIN:VEVENT\r\nUID:piano-1\r\nDTSTART;TZID=America/Vancouver:20261003T171500\r\n"
    "DTEND;TZID=America/Vancouver:20261003T180000\r\nRRULE:FREQ=WEEKLY;BYDAY=SA\r\n"
    "EXDATE;TZID=America/Vancouver:20261010T171500\r\nSUMMARY:钢琴课\r\nDESCRIPTION:安排：到达\r\n"
    "SEQUENCE:0\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")

# Reproduces a real case: a school-run series with RRULE UNTIL (end of school year). update_series must refuse to copy
# such an RRULE by default (whether UNTIL carries over is a human decision) unless rrule is passed explicitly.
SCHOOL_RUN = (
    "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Apple Inc.//iCloud//EN\r\n"
    "BEGIN:VEVENT\r\nUID:school-run-1\r\nDTSTART;TZID=America/Vancouver:20261005T080000\r\n"
    "DTEND;TZID=America/Vancouver:20261005T083000\r\n"
    "RRULE:FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;UNTIL=20270625T151500Z\r\n"
    "SUMMARY:出发送 Mia 上学\r\nSEQUENCE:0\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")


class FakeCalDAV:
    def __init__(self):
        self.res = {COL + "piano-1.ics": ("e1", PIANO), COL + "school-run-1.ics": ("s1", SCHOOL_RUN)}
        self.n = 1
        self.puts = 0
        self.put_attempts = 0
        self.fail_next_put_with = None
        self.fail_put_at = None          # (which put call — 1-based, HTTP status to return)

    def run(self, argv, input=None, timeout=60):
        p = json.loads(base64.b64decode(shlex.split(argv[-1])[-1]))
        # the password comes from the secret table and travels over stdin with the script; never in argv / params (visible in remote ps)
        assert "secret_key" not in p and "password" not in json.dumps(p)
        assert FAKE_CALDAV_PW not in " ".join(argv) and FAKE_CALDAV_PW not in json.dumps(p)
        assert repr({"password": FAKE_CALDAV_PW}) in (input or "")
        op = p["op"]
        if op == "report":
            out = {"resources": [{"href": h, "etag": e, "ics": t} for h, (e, t) in self.res.items()]}
        elif op == "get":
            e = self.res.get(p["href"])
            out = {"found": bool(e), "etag": e[0] if e else "", "ics": e[1] if e else ""}
        elif op == "put":
            self.put_attempts += 1
            if self.fail_next_put_with:
                st, self.fail_next_put_with = self.fail_next_put_with, None
                return 0, json.dumps({"status": st, "ok": False, "precondition_failed": st == 412}), ""
            if self.fail_put_at and self.put_attempts == self.fail_put_at[0]:
                st = self.fail_put_at[1]
                return 0, json.dumps({"status": st, "ok": False, "precondition_failed": st == 412}), ""
            cur = self.res.get(p["href"])
            if p["if_match"] is None and cur:
                out = {"status": 412, "ok": False, "precondition_failed": True}
            elif p["if_match"] is not None and (not cur or cur[0] != p["if_match"]):
                out = {"status": 412, "ok": False, "precondition_failed": True}
            else:
                self.n += 1
                self.puts += 1
                self.res[p["href"]] = (f"e{self.n}", p["ics"])
                out = {"status": 201, "ok": True, "etag": f"e{self.n}"}
        elif op == "delete":
            cur = self.res.get(p["href"])
            if not p.get("if_match") or not cur or cur[0] != p["if_match"]:
                out = {"status": 412, "ok": False, "precondition_failed": True}
            else:
                del self.res[p["href"]]
                out = {"status": 204, "ok": True, "precondition_failed": False}
        else:
            out = {"error": "op"}
        return 0, json.dumps(out, ensure_ascii=False) + "\n", ""


def write_caps_enabled(tmp_path) -> Path:
    d = tmp_path / "cfg"
    d.mkdir()
    for f in (ROOT / "config").glob("*.toml"):
        t = f.read_text()
        if f.name == "capabilities.toml":
            t = t.replace('status = "disabled"', 'status = "enabled"\nverified = "test"')
        (d / f.name).write_text(t)
    return d


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "America/Vancouver")
    fake = FakeCalDAV()
    reg = C.load(write_caps_enabled(tmp_path))
    ex = Executor(reg, Store(tmp_path / "g.db"), run=fake.run, lock_dir=tmp_path / "l",
                  now=lambda: datetime(2026, 10, 17, 9, 0, tzinfo=VAN))
    return ex, fake


def go(ex, cap, params, rid):
    return ex.execute(cap, params, principal_kind="cli", principal_id="alex", request_id=rid)


def test_create_event_is_silent_tagged_and_idempotent(setup):
    ex, fake = setup
    params = {"title": "Mia 看牙", "date": "2026-10-22", "start": "15:30", "duration_min": "45",
              "location": "CRC", "arrangement": "外出"}
    a = go(ex, "calendar.create_event", params, "rq-1")
    assert a.status == "succeeded", a.as_dict()
    href = W.href_for("gideon-rq-1")
    ev = I.master(I.parse(fake.res[href][1]))
    assert I.parse_when(ev.get("DTSTART")) == datetime(2026, 10, 22, 15, 30, tzinfo=VAN)
    assert "安排：外出" in I.unescape_text(ev.get("DESCRIPTION").value)
    assert not I.has_alarm(fake.res[href][1])                         # fails if: a VALARM is added
    b = go(ex, "calendar.create_event", params, "rq-1")
    assert b.receipt.replayed and fake.puts == 1                      # retrying the same request does not create a second event


def test_create_survives_lost_receipt_without_duplicate(setup, tmp_path):
    # receipt store lost (new machine / crash), same request_id again: PUT If-None-Match 412 -> read-back confirms -> no second event
    ex, fake = setup
    params = {"title": "家长会", "date": "2026-10-30", "start": "09:00"}
    go(ex, "calendar.create_event", params, "rq-2")
    ex.store = Store(tmp_path / "fresh.db")
    again = go(ex, "calendar.create_event", params, "rq-2")
    assert again.status == "succeeded" and fake.puts == 1
    assert again.receipt.result["already_existed"]


def test_cancel_one_occurrence_adds_exdate_in_series_tz(setup):
    ex, fake = setup
    out = go(ex, "calendar.cancel_occurrence",
             {"uid": "piano-1", "occurrence": "2026-10-24T17:15:00-07:00"}, "rq-3")
    assert out.status == "succeeded", out.as_dict()
    m = I.master(I.parse(fake.res[COL + "piano-1.ics"][1]))
    ex_vals = [v for p in m.all("EXDATE") for v in p.value.split(",")]
    assert "20261024T171500" in ex_vals and "20261010T171500" in ex_vals   # existing exceptions kept
    assert all(p.params.get("TZID") == "America/Vancouver" for p in m.all("EXDATE"))


def test_cancel_with_wrong_clock_time_is_rejected_before_write(setup):
    ex, fake = setup
    out = go(ex, "calendar.cancel_occurrence", {"uid": "piano-1", "occurrence": "2026-10-24T16:00:00-07:00"}, "rq-4")
    assert out.status == "failed" and fake.puts == 0


def test_move_one_occurrence_keeps_duration(setup):
    ex, fake = setup
    out = go(ex, "calendar.move_occurrence", {"uid": "piano-1", "occurrence": "2026-10-24T17:15:00-07:00",
                                              "new_start": "2026-10-24T16:00:00"}, "rq-5")
    assert out.status == "succeeded", out.as_dict()
    cal = I.parse(fake.res[COL + "piano-1.ics"][1])
    ov = [e for e in cal.events() if e.get("RECURRENCE-ID")][0]
    assert ov.get("RECURRENCE-ID").value == "20261024T171500"
    assert I.parse_when(ov.get("DTSTART")) == datetime(2026, 10, 24, 16, 0, tzinfo=VAN)
    assert I.parse_when(ov.get("DTEND")) == datetime(2026, 10, 24, 16, 45, tzinfo=VAN)
    assert I.unescape_text(ov.get("SUMMARY").value) == "钢琴课"


def test_concurrent_edit_412_is_failed_not_overwritten(setup):
    # Fails if: on an ETag mismatch the write overwrites a family member's fresh edit
    ex, fake = setup
    fake.fail_next_put_with = 412
    before = fake.res[COL + "piano-1.ics"]
    out = go(ex, "calendar.cancel_occurrence", {"uid": "piano-1", "occurrence": "2026-10-24T17:15:00-07:00"}, "rq-6")
    assert out.status == "failed" and "别人改过" in out.message
    assert fake.res[COL + "piano-1.ics"] == before


def test_unknown_uid_fails_before_effect(setup):
    ex, fake = setup
    out = go(ex, "calendar.cancel_occurrence", {"uid": "nope", "occurrence": "2026-10-24T17:15:00-07:00"}, "rq-7")
    assert out.status == "failed" and fake.puts == 0


def test_disabled_in_repo_until_live_acceptance():
    # Fails if: write capabilities are enabled without live verification
    reg = C.load(ROOT / "config")
    for cid in ("calendar.create_event", "calendar.cancel_occurrence", "calendar.move_occurrence",
               "calendar.update_series"):
        c = reg.capability(cid)
        assert c.status == "disabled" or c.verified


# ---------- update_series: old series gets UNTIL + new series (fixes timezone offsets baked into the old series) ----------

def test_update_series_splits_old_series_and_forks_new_with_home_tz(setup):
    ex, fake = setup
    out = go(ex, "calendar.update_series",
             {"uid": "piano-1", "until": "2026-10-24T17:15:00-07:00", "new_start": "2026-11-07T17:15:00"},
             "rq-u1")
    assert out.status == "succeeded", out.as_dict()
    old = I.master(I.parse(fake.res[COL + "piano-1.ics"][1]))
    # old series: original RRULE pattern (BYDAY=SA) and EXDATEs kept, only a UTC UNTIL added (RFC 5545 requirement)
    assert "BYDAY=SA" in old.get("RRULE").value
    until_val = I.rrule_until(old.get("RRULE").value)
    assert until_val is not None and until_val.endswith("Z")
    assert until_val == I.utc_stamp(datetime(2026, 10, 24, 17, 15, tzinfo=VAN))
    ex_vals = [v for p in old.all("EXDATE") for v in p.value.split(",")]
    assert "20261010T171500" in ex_vals
    new_href = out.receipt.result["new_href"]
    new_m = I.master(I.parse(fake.res[new_href][1]))
    assert new_m.get("UID").value not in ("piano-1", "")
    assert I.unescape_text(new_m.get("SUMMARY").value) == "钢琴课"
    assert I.unescape_text(new_m.get("DESCRIPTION").value) == "安排：到达"
    # Fails if: the new series DTSTART is baked into an absolute UTC instant (no TZID) — it would go wrong across DST like the old one
    assert new_m.get("DTSTART").params.get("TZID") == "America/Vancouver"
    assert I.parse_when(new_m.get("DTSTART")) == datetime(2026, 11, 7, 17, 15, tzinfo=VAN)
    assert I.parse_when(new_m.get("DTEND")) - I.parse_when(new_m.get("DTSTART")) == timedelta(minutes=45)
    assert new_m.get("RRULE").value == "FREQ=WEEKLY;BYDAY=SA"      # copies the old pattern, no UNTIL
    assert not I.has_alarm(fake.res[new_href][1])


def test_update_series_is_idempotent_on_replay(setup):
    ex, fake = setup
    params = {"uid": "piano-1", "until": "2026-10-24T17:15:00-07:00", "new_start": "2026-11-07T17:15:00"}
    a = go(ex, "calendar.update_series", params, "rq-u1b")
    assert a.status == "succeeded", a.as_dict()
    puts_after_first = fake.puts
    b = go(ex, "calendar.update_series", params, "rq-u1b")
    assert b.receipt.replayed and fake.puts == puts_after_first      # same request retried: no second split


def test_update_series_wrong_clock_time_rejected_before_write(setup):
    ex, fake = setup
    out = go(ex, "calendar.update_series",
             {"uid": "piano-1", "until": "2026-10-24T16:00:00-07:00", "new_start": "2026-11-07T17:15:00"},
             "rq-u2")
    assert out.status == "failed" and fake.puts == 0


def test_update_series_with_until_or_count_requires_explicit_rrule(setup):
    # Fails if: the original RRULE has UNTIL (e.g. end of school year) and update_series copies it without asking — either
    # carrying a wrong end over or silently dropping it into an infinite series; neither may be guessed: refuse, require rrule
    ex, fake = setup
    out = go(ex, "calendar.update_series",
             {"uid": "school-run-1", "until": "2026-10-23T08:00:00-07:00", "new_start": "2026-11-02T08:00:00"},
             "rq-u3")
    assert out.status == "failed" and fake.puts == 0
    assert "UNTIL" in out.message or "COUNT" in out.message


def test_update_series_with_explicit_rrule_overrides_default_copy(setup):
    ex, fake = setup
    out = go(ex, "calendar.update_series",
             {"uid": "school-run-1", "until": "2026-10-23T08:00:00-07:00", "new_start": "2026-11-02T08:00:00",
              "rrule": "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR"}, "rq-u4")
    assert out.status == "succeeded", out.as_dict()
    new_m = I.master(I.parse(fake.res[out.receipt.result["new_href"]][1]))
    assert new_m.get("RRULE").value == "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR"


def test_update_series_second_put_failure_is_unknown_not_failed(setup):
    # Fails if: after the old series got UNTIL (step one really applied), a failed new-series step is recorded as failed —
    # that suggests nothing happened and invites a rerun although the old series changed; it must be unknown, never auto-rerun
    ex, fake = setup
    fake.fail_put_at = (2, 500)
    before_old = fake.res[COL + "piano-1.ics"]
    out = go(ex, "calendar.update_series",
             {"uid": "piano-1", "until": "2026-10-24T17:15:00-07:00", "new_start": "2026-11-07T17:15:00"},
             "rq-u5")
    assert out.status == "unknown", out.as_dict()
    assert fake.res[COL + "piano-1.ics"] != before_old                 # the old series really changed; not "nothing happened"


# ---------- ics.py: pure functions used by update_series ----------

def test_new_series_writes_local_wall_time_with_tzid_not_baked_utc():
    # Fails if: the new DTSTART is an absolute UTC instant — the original bug (old offset baked into the RRULE) in a new
    # form; it must be local clock time + TZID so subscribers convert with current tzdata
    text = I.new_series(uid="u1", summary="测试", start=datetime(2026, 11, 7, 17, 15, tzinfo=VAN),
                       end=datetime(2026, 11, 7, 18, 0, tzinfo=VAN), rrule="FREQ=WEEKLY;BYDAY=SA",
                       tzid="America/Vancouver", now=datetime(2026, 10, 19, tzinfo=timezone.utc))
    assert "DTSTART;TZID=America/Vancouver:20261107T171500" in text
    assert "Z\r\n" not in text.split("DTSTART")[1].split("\r\n")[0]    # not UTC Z form
    assert not I.has_alarm(text)


def test_until_value_is_utc_when_dtstart_has_tzid():
    # RFC 5545 3.3.10: with a TZID DTSTART, RRULE UNTIL must be UTC, not TZID
    dtstart = I.Prop("DTSTART", {"TZID": "America/Vancouver"}, "20261003T171500")
    v = I.until_value(dtstart, datetime(2026, 10, 24, 17, 15, tzinfo=VAN))
    assert v.endswith("Z") and "TZID" not in v


def test_rrule_has_until_or_count_detects_either():
    assert I.rrule_has_until_or_count("FREQ=WEEKLY;BYDAY=SA;UNTIL=20270101T000000Z")
    assert I.rrule_has_until_or_count("FREQ=WEEKLY;COUNT=10")
    assert not I.rrule_has_until_or_count("FREQ=WEEKLY;BYDAY=SA")


# ---------- ics round-trip and line folding ----------

def test_roundtrip_and_fold_utf8():
    long = "很长的中文描述" * 20
    t = I.new_event(uid="u", summary="测试", start=datetime(2026, 1, 1, 9, tzinfo=VAN),
                    end=datetime(2026, 1, 1, 10, tzinfo=VAN), now=datetime(2026, 1, 1, tzinfo=timezone.utc),
                    description=long)
    assert all(len(line.encode()) <= 75 for line in t.split("\r\n"))
    ev = I.master(I.parse(t))
    assert I.unescape_text(ev.get("DESCRIPTION").value) == long


# ---------- remote script parameter allow-list ----------

def run_node(payload):
    arg = base64.b64encode(json.dumps(payload).encode()).decode()
    p = subprocess.run([sys.executable, str(ROOT / "src/gideon/node/caldav.py"), arg], capture_output=True, text=True)
    return json.loads(p.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("payload", [
    {"op": "get", **W.FAMILY, "href": "/000000000/calendars/other/x.ics"},           # another calendar
    {"op": "get", **W.FAMILY, "href": COL + "../x.ics"},                               # path traversal
    {"op": "get", **dict(W.FAMILY, calendar_url="https://evil.example.com/cal/"), "href": "/cal/x.ics"},
    {"op": "delete", **W.FAMILY, "href": COL + "x.ics"},                               # delete requires if_match
])
def test_node_caldav_rejects_out_of_scope_requests(payload):
    assert "error" in run_node(payload)


# ---------------- delete / field edits / duplicate check before writing ----------------
# Each test turns red when the guard named in its comment is removed.

def _put_single(fake, uid, title, start_utc, loc=""):
    text = I.new_event(uid=uid, summary=title, start=start_utc, end=start_utc + timedelta(minutes=30),
                       now=datetime(2026, 10, 1, tzinfo=timezone.utc), location=loc,
                       description="(由 Gideon 创建)")
    fake.res[W.href_for(uid)] = ("x1", text)


def test_delete_event_removes_single_and_reads_back(setup):
    ex, fake = setup
    _put_single(fake, "gideon-old", "钢琴课", datetime(2026, 10, 31, 21, 15, tzinfo=timezone.utc))
    out = go(ex, "calendar.delete_event", {"uid": "gideon-old"}, "d-1")
    assert out.status == "succeeded", out.as_dict()
    assert W.href_for("gideon-old") not in fake.res
    assert out.receipt.result["deleted_etag"] == "x1"


def test_delete_event_refuses_recurring_series(setup):
    # red: without the RRULE check the whole weekly lesson series is deleted
    ex, fake = setup
    out = go(ex, "calendar.delete_event", {"uid": "piano-1"}, "d-2")
    assert out.status == "failed" and "cancel_occurrence" in out.message
    assert COL + "piano-1.ics" in fake.res


def test_delete_event_etag_conflict_deletes_nothing(setup):
    ex, fake = setup
    _put_single(fake, "gideon-old", "钢琴课", datetime(2026, 10, 31, 21, 15, tzinfo=timezone.utc))
    orig = fake.run

    def racy(argv, input=None, timeout=60):
        p = json.loads(base64.b64decode(shlex.split(argv[-1])[-1]))
        if p["op"] == "delete":
            return 0, json.dumps({"status": 412, "ok": False, "precondition_failed": True}), ""
        return orig(argv, input=input, timeout=timeout)
    ex.run = racy
    out = go(ex, "calendar.delete_event", {"uid": "gideon-old"}, "d-3")
    assert out.status == "failed" and W.href_for("gideon-old") in fake.res


def test_update_event_single_changes_location_title_time(setup):
    ex, fake = setup
    _put_single(fake, "gideon-one", "钢琴课", datetime(2026, 10, 31, 21, 15, tzinfo=timezone.utc))
    out = go(ex, "calendar.update_event",
             {"uid": "gideon-one", "location": "6160 Willow Lane #120", "title": "钢琴课(Mia)",
              "start": "2026-10-31T14:30:00-07:00", "end": "2026-10-31T15:00:00-07:00"}, "u-1")
    assert out.status == "succeeded", out.as_dict()
    ev = I.master(I.parse(fake.res[W.href_for("gideon-one")][1]))
    assert I.unescape_text(ev.get("LOCATION").value) == "6160 Willow Lane #120"
    assert I.unescape_text(ev.get("SUMMARY").value) == "钢琴课(Mia)"
    assert I.parse_when(ev.get("DTSTART")) == datetime(2026, 10, 31, 14, 30, tzinfo=VAN)
    assert "(由 Gideon 创建)" in I.unescape_text(ev.get("DESCRIPTION").value)


def test_update_event_series_scope_sets_location_and_keeps_rrule(setup):
    ex, fake = setup
    out = go(ex, "calendar.update_event", {"uid": "piano-1", "location": "6160 Willow Lane #120"}, "u-2")
    assert out.status == "succeeded", out.as_dict()
    m = I.master(I.parse(fake.res[COL + "piano-1.ics"][1]))
    assert I.unescape_text(m.get("LOCATION").value) == "6160 Willow Lane #120"
    assert m.get("RRULE").value == "FREQ=WEEKLY;BYDAY=SA" and "安排：到达" in I.unescape_text(m.get("DESCRIPTION").value)


def test_update_event_occurrence_scope_only_touches_that_one(setup):
    # red: occurrence scope edits the master -> the whole series gets the location
    ex, fake = setup
    out = go(ex, "calendar.update_event",
             {"uid": "piano-1", "scope": "occurrence", "occurrence": "2026-10-24T17:15:00-07:00",
              "location": "临时教室"}, "u-3")
    assert out.status == "succeeded", out.as_dict()
    cal = I.parse(fake.res[COL + "piano-1.ics"][1])
    assert I.master(cal).get("LOCATION") is None
    ov = [e for e in cal.events() if e.get("RECURRENCE-ID") is not None]
    assert len(ov) == 1 and I.unescape_text(ov[0].get("LOCATION").value) == "临时教室"
    assert I.parse_when(ov[0].get("DTSTART")) == datetime(2026, 10, 24, 17, 15, tzinfo=VAN)


def test_update_event_following_splits_series_with_new_fields(setup):
    ex, fake = setup
    out = go(ex, "calendar.update_event",
             {"uid": "piano-1", "scope": "following", "occurrence": "2026-10-24T17:15:00-07:00",
              "location": "新教室"}, "u-4")
    assert out.status == "succeeded", out.as_dict()
    old = I.master(I.parse(fake.res[COL + "piano-1.ics"][1]))
    assert I.rrule_until(old.get("RRULE").value)
    nm = I.master(I.parse(fake.res[W.href_for(out.receipt.result["new_uid"])][1]))
    assert I.unescape_text(nm.get("LOCATION").value) == "新教室" and nm.get("RRULE").value == "FREQ=WEEKLY;BYDAY=SA"
    assert I.parse_when(nm.get("DTSTART")) == datetime(2026, 10, 24, 17, 15, tzinfo=VAN)


def test_update_event_rejects_bad_scope_usage(setup):
    ex, fake = setup
    assert go(ex, "calendar.update_event", {"uid": "piano-1", "scope": "occurrence", "location": "x"}, "u-5").status == "failed"
    assert go(ex, "calendar.update_event", {"uid": "piano-1"}, "u-6").status == "failed"
    _put_single(fake, "gideon-one", "课", datetime(2026, 10, 31, 21, 15, tzinfo=timezone.utc))
    r = go(ex, "calendar.update_event", {"uid": "gideon-one", "scope": "following",
                                         "occurrence": "2026-10-31T14:15:00-07:00", "location": "x"}, "u-7")
    assert r.status == "failed" and fake.puts == 0


def test_create_event_refuses_duplicate_of_series_occurrence_and_advises(setup):
    # red: without the duplicate check, a second event is created although the lesson series already has 2026-10-31
    ex, fake = setup
    out = go(ex, "calendar.create_event", {"title": "钢琴课", "date": "2026-10-31", "start": "14:15"}, "c-1")
    assert out.status == "failed" and fake.puts == 0
    assert "calendar.move_occurrence" in out.message and "piano-1" in out.message


def test_create_event_duplicate_check_sees_gideon_made_single_and_proposes_delete(setup):
    ex, fake = setup
    _put_single(fake, "gideon-dup", "钢琴课", datetime(2026, 11, 3, 22, 15, tzinfo=timezone.utc))
    out = go(ex, "calendar.create_event", {"title": "钢琴课 Mia", "date": "2026-11-03", "start": "16:00"}, "c-2")
    assert out.status == "failed" and "delete_event" in out.message and "Gideon 建的" in out.message


def test_create_event_ignores_cancelled_occurrence_and_unrelated_title(setup):
    # the 2026-10-10 lesson is cancelled via EXDATE -> not a duplicate; other titles are not blocked
    ex, fake = setup
    assert go(ex, "calendar.create_event", {"title": "钢琴课", "date": "2026-10-10", "start": "14:15"}, "c-3").status == "succeeded"
    assert go(ex, "calendar.create_event", {"title": "看牙", "date": "2026-10-31", "start": "14:15"}, "c-4").status == "succeeded"


def test_create_event_force_new_bypasses_duplicate_check(setup):
    ex, fake = setup
    out = go(ex, "calendar.create_event",
             {"title": "钢琴课", "date": "2026-10-31", "start": "14:15", "force_new": "true"}, "c-5")
    assert out.status == "succeeded", out.as_dict()


def test_create_event_dup_scope_same_day_all_day(setup):
    # Fails if: same_day_all_day still blocks on adjacent days / timed events; or default nearby is loosened too
    ex, fake = setup
    allday = {"title": "运动会", "start": "00:00", "all_day": "true"}
    assert go(ex, "calendar.create_event", {**allday, "date": "2026-11-20"}, "d-1").status == "succeeded"
    nearby = go(ex, "calendar.create_event", {**allday, "date": "2026-11-21"}, "d-2")
    assert nearby.status == "failed" and "前后已有" in nearby.message                       # default nearby still blocks
    ok = go(ex, "calendar.create_event", {**allday, "date": "2026-11-21", "dup_scope": "same_day_all_day"}, "d-3")
    assert ok.status == "succeeded", ok.as_dict()
    _put_single(fake, "timed-22", "运动会", datetime(2026, 11, 22, 17, 0, tzinfo=timezone.utc))
    assert go(ex, "calendar.create_event", {**allday, "date": "2026-11-22", "dup_scope": "same_day_all_day"},
              "d-4").status == "succeeded"                                                # a timed event that day does not count
    same = go(ex, "calendar.create_event", {**allday, "date": "2026-11-21", "dup_scope": "same_day_all_day"}, "d-5")
    assert same.status == "failed" and W.SAME_DAY_ALL_DAY_MARK in same.message and fake.puts == 3


def test_create_event_same_day_all_day_sees_daily_series_on_target_day(setup):
    # Fails if: an all-day DAILY series hits the previous day and the target day, find_duplicates reports only the earliest,
    # and same_day_all_day filters it out -> a duplicate all-day event is created on the target day
    ex, fake = setup
    text = I.new_event(uid="camp-1", summary="夏令营", start=date(2026, 11, 1), end=date(2026, 11, 2),
                       now=datetime(2026, 10, 1, tzinfo=timezone.utc)).replace("END:VEVENT", "RRULE:FREQ=DAILY\r\nEND:VEVENT", 1)
    fake.res[COL + "camp-1.ics"] = ("e1", text)
    out = go(ex, "calendar.create_event", {"title": "夏令营", "date": "2026-11-21", "start": "00:00", "all_day": "true",
                                           "dup_scope": "same_day_all_day"}, "d-6")
    assert out.status == "failed" and W.SAME_DAY_ALL_DAY_MARK in out.message and fake.puts == 0


def test_create_event_same_day_all_day_multi_day_and_rrule_count(setup):
    # Fails if: (1) a multi-day all-day event is judged by DTSTART only, so a covered target day is still created;
    # (2) RRULE COUNT is ignored, so a series that ended the day before blocks the target day
    ex, fake = setup
    trip = I.new_event(uid="trip-1", summary="露营", start=date(2026, 11, 20), end=date(2026, 11, 23),
                       now=datetime(2026, 10, 1, tzinfo=timezone.utc))
    fake.res[COL + "trip-1.ics"] = ("t1", trip)
    allday = {"start": "00:00", "all_day": "true", "dup_scope": "same_day_all_day"}
    out = go(ex, "calendar.create_event", {**allday, "title": "露营", "date": "2026-11-21"}, "d-8")
    assert out.status == "failed" and W.SAME_DAY_ALL_DAY_MARK in out.message
    assert go(ex, "calendar.create_event", {**allday, "title": "露营", "date": "2026-11-23"}, "d-9").status == "succeeded"
    camp = I.new_event(uid="camp-2", summary="冬令营", start=date(2026, 11, 18), end=date(2026, 11, 19),
                       now=datetime(2026, 10, 1, tzinfo=timezone.utc)).replace("END:VEVENT", "RRULE:FREQ=DAILY;COUNT=3\r\nEND:VEVENT", 1)
    fake.res[COL + "camp-2.ics"] = ("c2", camp)                                   # three occurrences: 11-18 / 19 / 20
    assert go(ex, "calendar.create_event", {**allday, "title": "冬令营", "date": "2026-11-21"}, "d-10").status == "succeeded"
    blocked = go(ex, "calendar.create_event", {**allday, "title": "冬令营", "date": "2026-11-20"}, "d-11")
    assert blocked.status == "failed" and W.SAME_DAY_ALL_DAY_MARK in blocked.message


def test_create_event_same_day_all_day_multi_day_weekly_series(setup):
    # Fails if: a multi-day all-day series is checked only on each DTSTART day, ignoring the DTEND / DURATION span -> a
    # three-day series starting Mondays misses Tuesday / Wednesday; or the span overshoots to Thursday; or a cancelled one still blocks
    ex, fake = setup
    allday = {"start": "00:00", "all_day": "true", "dup_scope": "same_day_all_day"}
    wk = I.new_event(uid="wk-3", summary="周营", start=date(2026, 11, 2), end=date(2026, 11, 5),     # Mon-Wed
                     now=datetime(2026, 10, 1, tzinfo=timezone.utc)).replace(
        "END:VEVENT", "RRULE:FREQ=WEEKLY\r\nEXDATE;VALUE=DATE:20261116\r\nEND:VEVENT", 1)
    fake.res[COL + "wk-3.ics"] = ("w3", wk)
    for i, d in enumerate(("2026-11-10", "2026-11-11", "2026-11-09")):          # week two Tue / Wed / Mon
        out = go(ex, "calendar.create_event", {**allday, "title": "周营", "date": d}, f"wk-{i}")
        assert out.status == "failed" and W.SAME_DAY_ALL_DAY_MARK in out.message, (d, out.as_dict())
    assert go(ex, "calendar.create_event", {**allday, "title": "周营", "date": "2026-11-12"}, "wk-thu").status == "succeeded"
    assert go(ex, "calendar.create_event", {**allday, "title": "周营", "date": "2026-11-17"}, "wk-ex").status == "succeeded"  # the 11-16 occurrence is cancelled
    moved = ("BEGIN:VEVENT\r\nUID:wk-3\r\nRECURRENCE-ID;VALUE=DATE:20261123\r\nDTSTART;VALUE=DATE:20261130\r\n"
             "DTEND;VALUE=DATE:20261203\r\nSUMMARY:周营\r\nEND:VEVENT\r\nEND:VCALENDAR")
    fake.res[COL + "wk-3.ics"] = ("w3", wk.replace("END:VCALENDAR", moved, 1))        # the 11-23 occurrence moved to three days from 11-30
    assert go(ex, "calendar.create_event", {**allday, "title": "周营", "date": "2026-11-24"}, "wk-mv").status == "succeeded"
    on_moved = go(ex, "calendar.create_event", {**allday, "title": "周营", "date": "2026-12-02"}, "wk-mv2")
    assert on_moved.status == "failed" and W.SAME_DAY_ALL_DAY_MARK in on_moved.message
    dur = I.new_event(uid="dur-2", summary="冬训", start=date(2026, 11, 3), end=date(2026, 11, 4),
                      now=datetime(2026, 10, 1, tzinfo=timezone.utc)).replace("DTEND;VALUE=DATE:20261104", "DURATION:P2D").replace(
        "END:VEVENT", "RRULE:FREQ=WEEKLY\r\nEND:VEVENT", 1)
    assert "DURATION:P2D" in dur
    fake.res[COL + "dur-2.ics"] = ("d2", dur)                                    # two days from each Tuesday (DURATION form)
    blocked = go(ex, "calendar.create_event", {**allday, "title": "冬训", "date": "2026-11-18"}, "dur-wed")
    assert blocked.status == "failed" and W.SAME_DAY_ALL_DAY_MARK in blocked.message
    assert go(ex, "calendar.create_event", {**allday, "title": "冬训", "date": "2026-11-19"}, "dur-thu").status == "succeeded"


def test_all_day_span_reads_dtend_duration_and_caps(setup):
    # Fails if: span ignores DURATION / weeks; timed events count as multi-day; odd values are not guarded (0 days,
    # overflow); the span is capped -> late days of year-long series / events missed; a huge DURATION crashes the check
    def ev(extra):
        return I.parse("BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:x\r\nDTSTART;VALUE=DATE:20261102\r\n" + extra
                       + "END:VEVENT\r\nEND:VCALENDAR\r\n").events()[0]
    d0 = date(2026, 11, 2)
    assert W._all_day_span(ev("DTEND;VALUE=DATE:20261105\r\n"), d0) == 3
    assert W._all_day_span(ev("DURATION:P1W2D\r\n"), d0) == 9
    assert W._all_day_span(ev("DURATION:PT0S\r\n"), d0) == 1
    assert W._all_day_span(ev("DURATION:P99999999D\r\n"), d0) == (date.max - d0).days + 1   # huge value does not overflow
    assert W._all_day_span(ev("DTEND;VALUE=DATE:20281102\r\n"), d0) == 731     # one-offs are not capped: a two-year span uses the real DTEND
    assert W._all_day_span(ev(""), d0) == 1
    assert W._all_day_span(ev("DTEND;VALUE=DATE:20261105\r\n"), datetime(2026, 11, 2, 9, tzinfo=timezone.utc)) == 1
    ex, fake = setup
    allday = {"start": "00:00", "all_day": "true", "dup_scope": "same_day_all_day"}
    huge = I.new_event(uid="huge-1", summary="巨长", start=date(2026, 1, 1), end=date(2026, 1, 2),
                       now=datetime(2024, 10, 1, tzinfo=timezone.utc)).replace("DTEND;VALUE=DATE:20260102", "DURATION:P99999999D")
    wk = I.new_event(uid="wkl-1", summary="长营", start=date(2025, 11, 3), end=date(2026, 12, 1),
                     now=datetime(2024, 10, 1, tzinfo=timezone.utc)).replace("END:VEVENT", "RRULE:FREQ=WEEKLY;INTERVAL=60\r\nEND:VEVENT", 1)
    fake.res.update({COL + "huge-1.ics": ("h", huge), COL + "wkl-1.ics": ("w", wk)})
    for t, rid in (("巨长", "sp-1"), ("长营", "sp-2")):                     # huge one-off neither crashes nor misses; a 393-day weekly series still blocks on day 380
        out = go(ex, "calendar.create_event", {**allday, "title": t, "date": "2026-11-18"}, rid)
        assert out.status == "failed" and W.SAME_DAY_ALL_DAY_MARK in out.message, (t, out.as_dict())


def test_multi_day_series_with_count_is_linear_and_exdate_still_counts(setup, monkeypatch):
    # Fails if: long-span COUNT series recount from DTSTART for every candidate start (quadratic hang); or the last COUNT
    # occurrence is wrong (an EXDATE-removed one not using up COUNT -> one extra occurrence)
    ex, fake = setup
    allday = {"start": "00:00", "all_day": "true", "dup_scope": "same_day_all_day"}
    old = I.new_event(uid="old-1", summary="老营", start=date(2016, 1, 4), end=date(2026, 11, 30),
                      now=datetime(2015, 10, 1, tzinfo=timezone.utc)).replace("END:VEVENT", "RRULE:FREQ=WEEKLY;COUNT=3\r\nEND:VEVENT", 1)
    fake.res[COL + "old-1.ics"] = ("o", old)
    calls = []
    real = W._series_hits
    monkeypatch.setattr(W, "_series_hits", lambda *a, **k: calls.append(1) or real(*a, **k))
    out = go(ex, "calendar.create_event", {**allday, "title": "老营", "date": "2026-11-18"}, "cnt-1")
    assert out.status == "failed" and W.SAME_DAY_ALL_DAY_MARK in out.message      # the span from the 3rd occurrence (2016-01-18) still covers it
    assert len(calls) < 200, len(calls)                                            # millions when quadratic
    monkeypatch.setattr(W, "_series_hits", real)
    ex3 = I.new_event(uid="cx-1", summary="集训", start=date(2026, 11, 18), end=date(2026, 11, 19),
                      now=datetime(2026, 10, 1, tzinfo=timezone.utc)).replace(
        "END:VEVENT", "RRULE:FREQ=DAILY;COUNT=3\r\nEXDATE;VALUE=DATE:20261119\r\nEND:VEVENT", 1)
    fake.res[COL + "cx-1.ics"] = ("c", ex3)                                       # 11-18 / (19 cancelled) / 20
    assert go(ex, "calendar.create_event", {**allday, "title": "集训", "date": "2026-11-21"}, "cnt-2").status == "succeeded"
    hit = go(ex, "calendar.create_event", {**allday, "title": "集训", "date": "2026-11-20"}, "cnt-3")
    assert hit.status == "failed" and W.SAME_DAY_ALL_DAY_MARK in hit.message
    assert W._series_last(I.parse(ex3).events()[0], timezone.utc, date(2026, 12, 31)) == date(2026, 11, 20)
    big = I.parse(ex3.replace("COUNT=3", "COUNT=100000000")).events()[0]          # huge COUNT: walk only to the window end
    assert W._series_last(big, timezone.utc, date(2026, 11, 25)) == date(2026, 11, 25)


def test_create_event_without_dup_scope_keeps_old_param_hash(setup):
    # Fails if: dup_scope gets a registered default -> it is filled into calls that omit it, so every old receipt replayed
    # with the same request_id has a different param hash and is rejected
    ex, fake = setup
    out = go(ex, "calendar.create_event", {"title": "看牙", "date": "2026-11-21", "start": "10:00"}, "d-7")
    assert out.status == "succeeded" and "dup_scope" not in out.receipt.params


def test_create_event_replay_same_request_id_not_blocked_by_own_event(setup, tmp_path):
    ex, fake = setup
    params = {"title": "家长会", "date": "2026-10-30", "start": "09:00"}
    go(ex, "calendar.create_event", params, "c-6")
    ex.store = Store(tmp_path / "fresh2.db")
    again = go(ex, "calendar.create_event", params, "c-6")
    assert again.status == "succeeded" and fake.puts == 1


def test_similar_title():
    assert W.similar_title("钢琴课", "Mia 钢琴课") and W.similar_title("Piano Lesson", "piano  lesson!")
    assert not W.similar_title("钢琴课", "看牙") and not W.similar_title("", "x")


# ---------------- review fixes, part 1 ----------------

def test_update_event_single_moved_more_than_a_day_still_finds_old_event(setup):
    # red: locating by the new start -> an event moved 5 days later cannot be found
    ex, fake = setup
    _put_single(fake, "gideon-mv", "课", datetime(2026, 10, 31, 21, 15, tzinfo=timezone.utc))
    out = go(ex, "calendar.update_event", {"uid": "gideon-mv", "start": "2026-11-05T14:15:00-07:00",
                                           "end": "2026-11-05T14:45:00-07:00"}, "r-1")
    assert out.status == "succeeded", out.as_dict()


def test_update_event_following_refuses_when_future_exdate_exists(setup):
    # red: without the EXDATE check, a cancelled occurrence after the split revives in the new series (split at 10-03; EXDATE 10-10 follows)
    ex, fake = setup
    out = go(ex, "calendar.update_event", {"uid": "piano-1", "scope": "following",
                                           "occurrence": "2026-10-03T17:15:00-07:00", "location": "x"}, "r-2")
    assert out.status == "failed" and "取消" in out.message and fake.puts == 0


def test_update_event_series_time_refuses_when_exdate_exists(setup):
    ex, fake = setup
    out = go(ex, "calendar.update_event", {"uid": "piano-1", "start": "2026-10-03T18:00:00-07:00"}, "r-3")
    assert out.status == "failed" and "following" in out.message and fake.puts == 0


def test_update_event_occurrence_end_before_start_rejected(setup):
    # red: end-only edits unchecked -> DTEND <= DTSTART written
    ex, fake = setup
    out = go(ex, "calendar.update_event", {"uid": "piano-1", "scope": "occurrence",
                                           "occurrence": "2026-10-24T17:15:00-07:00",
                                           "end": "2026-10-24T16:00:00-07:00"}, "r-4")
    assert out.status == "failed" and fake.puts == 0


def test_verify_update_checks_dtend_for_single(setup):
    ex, fake = setup
    _put_single(fake, "gideon-ve", "课", datetime(2026, 10, 31, 21, 15, tzinfo=timezone.utc))
    href = W.href_for("gideon-ve")
    ctx = type("C", (), {"run": fake.run, "request_id": "v", "now": lambda self: datetime(2026, 10, 17, tzinfo=VAN)})()
    res = {"href": href, "scope": "series"}
    ok, _ = W.verify_update({"uid": "gideon-ve", "end": datetime(2026, 10, 31, 15, 0, tzinfo=VAN)}, res, ctx)
    assert not ok                                    # actual DTEND = 14:45 PDT (21:15Z + 30 min)
    ok, _ = W.verify_update({"uid": "gideon-ve", "end": datetime(2026, 10, 31, 14, 45, tzinfo=VAN)}, res, ctx)
    assert ok


# ---------------- review fixes, part 2 ----------------

def test_following_converts_utc_input_to_home_tz(setup):
    # red: no conversion -> 00:15Z written as local 00:15
    ex, fake = setup
    out = go(ex, "calendar.update_event", {"uid": "piano-1", "scope": "following",
             "occurrence": "2026-10-24T17:15:00-07:00", "start": "2026-10-25T00:15:00Z", "location": "x"}, "r2-1")
    assert out.status == "succeeded", out.as_dict()
    nm = I.master(I.parse(fake.res[W.href_for(out.receipt.result["new_uid"])][1]))
    assert I.parse_when(nm.get("DTSTART")) == datetime(2026, 10, 24, 17, 15, tzinfo=VAN)


def test_series_scope_text_change_reaches_untouched_overrides_only(setup):
    # red: override events not updated -> a rescheduled occurrence still lacks the location
    ex, fake = setup
    go(ex, "calendar.move_occurrence", {"uid": "piano-1", "occurrence": "2026-10-24T17:15:00-07:00",
                                        "new_start": "2026-10-24T14:15:00-07:00"}, "r2-2a")
    out = go(ex, "calendar.update_event", {"uid": "piano-1", "location": "总教室"}, "r2-2")
    assert out.status == "succeeded", out.as_dict()
    cal = I.parse(fake.res[COL + "piano-1.ics"][1])
    assert all(I.unescape_text(e.get("LOCATION").value) == "总教室" for e in cal.events())


def test_series_time_change_allows_cross_midnight_end(setup):
    ex, fake = setup
    s = fake.res[COL + "school-run-1.ics"]
    fake.res[COL + "school-run-1.ics"] = (s[0], s[1].replace("UNTIL=20270625T151500Z", "BYDAY=MO").replace(";BYDAY=MO,TU,WE,TH,FR;BYDAY=MO", ";BYDAY=MO,TU,WE,TH,FR"))
    out = go(ex, "calendar.update_event", {"uid": "school-run-1", "start": "2026-10-05T23:00:00-07:00",
                                           "end": "2026-10-06T01:00:00-07:00"}, "r2-3")
    assert out.status == "succeeded", out.as_dict()


def test_following_verify_checks_new_series_end(setup):
    ex, fake = setup
    out = go(ex, "calendar.update_event", {"uid": "piano-1", "scope": "following",
             "occurrence": "2026-10-24T17:15:00-07:00", "end": "2026-10-24T19:00:00-07:00"}, "r2-4")
    assert out.status == "succeeded", out.as_dict()
    assert out.receipt.result["new_end"].startswith("2026-10-24T19:00")


# ---------------- CalDAV password from the secret table, injected via stdin ----------------

def test_node_caldav_without_injected_password_refuses_before_network():
    # Fails if: caldav.py falls back to /config/secrets.yaml or another source (instead of reporting a missing password)
    out = run_node({"op": "get", **W.FAMILY, "href": COL + "x.ics"})
    assert "CalDAV password not received" in out.get("error", "")


def test_injected_source_exposes_password_to_node_script():
    # Fails if: inject_secrets cannot replace the placeholder line (or produces an unreadable shape), or the injected source
    # no longer compiles (__future__ import displaced)
    from gideon.connectors import _remote as R
    src = (R.NODE_DIR / "caldav.py").read_text(encoding="utf-8")
    ns = {"__name__": "caldav_injected"}
    exec(compile(R.inject_secrets(src, "caldav.py", {"password": "p'w\"\\x"}), "caldav.py", "exec"), ns)
    assert ns["secret"]() == "p'w\"\\x"


def test_inject_secrets_needs_exactly_one_placeholder():
    # Fails if: a script without the placeholder is still sent (secret lost / misplaced) instead of failing before any remote call
    from gideon.connectors import _remote as R
    from gideon.core.executor import BeforeEffectError
    with pytest.raises(BeforeEffectError):
        R.inject_secrets("print(1)\n", "x.py", {"password": "pw"})


def test_caldav_secret_store_failure_is_failed_and_never_connects(monkeypatch):
    # Fails if: HA is contacted without a password (or it is recorded as unknown) — the password is fetched before any
    # remote call, so failure must be BeforeEffectError (calendar_write.caldav fetches via _prepare)
    from gideon import secretstore
    from gideon.core.executor import BeforeEffectError

    def boom(name):
        raise secretstore.SecretError("库里没有 " + name)
    monkeypatch.setattr(secretstore, "get", boom)
    calls = []

    class Ctx:
        run = staticmethod(lambda *a, **k: calls.append(a) or (0, "{}", ""))
    with pytest.raises(BeforeEffectError, match="icloud-caldav.pw"):
        W.caldav(Ctx, "put", href=W.href_for("u"), ics="x", if_match=None)
    assert calls == []


def test_remote_errors_redact_injected_secret(fake_caldav_pw):
    # Fails if: a remote error echoes the password (e.g. the source line) into the exception / receipt
    from gideon.connectors._remote import RemoteOutcomeUnknown

    class Ctx:
        run = staticmethod(lambda *a, **k: (1, "", "Traceback ... GIDEON_SECRETS = {'password': '" + fake_caldav_pw + "'}"))
    with pytest.raises(RemoteOutcomeUnknown) as ei:
        W.caldav(Ctx, "put", href=W.href_for("u"), ics="x", if_match=None)
    assert fake_caldav_pw not in str(ei.value) and "<打码>" in str(ei.value)


def test_create_all_day_event_writes_value_date_and_reads_back(setup):
    # Fails if: all_day=true still writes a timed DTSTART (a one-hour event at 00:00); DTEND is not the exclusive next day;
    # read-back compares all-day as timed (always mismatched -> unknown); a replay creates a second event
    from datetime import date
    ex, fake = setup
    params = {"title": "Mia 学校家庭日(EXS)", "date": "2026-11-25", "start": "00:00", "all_day": True}
    a = go(ex, "calendar.create_event", params, "fd-1")
    assert a.status == "succeeded" and a.receipt.verify["readback"] == "ok", a.as_dict()
    text = fake.res[W.href_for("gideon-fd-1")][1]
    ev = I.master(I.parse(text))
    assert I.parse_when(ev.get("DTSTART")) == date(2026, 11, 25) and I.parse_when(ev.get("DTEND")) == date(2026, 11, 26)
    assert "DTSTART;VALUE=DATE:20261125" in text and not I.has_alarm(text)
    b = go(ex, "calendar.create_event", params, "fd-1")
    assert b.receipt.replayed and fake.puts == 1


def test_all_day_readback_rejects_timed_event_under_same_uid(setup):
    # Fails if: a timed event with the same UID exists (lost receipt / created otherwise) and all-day read-back accepts it
    ex, fake = setup
    href = W.href_for("gideon-fd-2")
    fake.res[href] = ("e9", I.new_event(uid="gideon-fd-2", summary="Mia 学校家庭日(EXS)",
                                       start=datetime(2026, 11, 25, 0, 0, tzinfo=VAN), end=datetime(2026, 11, 25, 1, 0, tzinfo=VAN),
                                       now=datetime(2026, 11, 1, tzinfo=timezone.utc)))
    out = go(ex, "calendar.create_event", {"title": "Mia 学校家庭日(EXS)", "date": "2026-11-25", "start": "00:00",
                                            "all_day": True, "force_new": True}, "fd-2")
    assert out.status == "unknown" and out.receipt.verify["readback"] == "内容不符"


def test_update_event_notes_append_keeps_latest_description_and_is_idempotent(setup):
    # Fails if: notes_append is not applied to the note as it is at write time (an earlier-read note overwrites it and
    # edits made meanwhile are lost) / the old note is truncated / a rerun appends the same text again
    ex, fake = setup
    _put_single(fake, "gideon-one", "参观", datetime(2026, 10, 31, 16, 30, tzinfo=timezone.utc))
    href = W.href_for("gideon-one")
    etag, text = fake.res[href]
    fake.res[href] = (etag, text.replace("DESCRIPTION:(由 Gideon 创建)", "DESCRIPTION:" + "旧备注" * 600 + "\\nAlex 刚加的\\n(由 Gideon 创建)"))
    p = {"uid": "gideon-one", "notes_append": "[按 Gmail 更新] 开始 09:30 → 09:00", "require_single": True}
    out = go(ex, "calendar.update_event", p, "na-1")
    assert out.status == "succeeded", out.as_dict()
    desc = I.unescape_text(I.master(I.parse(fake.res[href][1])).get("DESCRIPTION").value)
    assert desc.startswith("旧备注" * 600) and "Alex 刚加的" in desc and desc.endswith("[按 Gmail 更新] 开始 09:30 → 09:00\n(由 Gideon 创建)")
    out = go(ex, "calendar.update_event", p, "na-2")                 # rerun with a new request_id: same text not appended again
    desc2 = I.unescape_text(I.master(I.parse(fake.res[href][1])).get("DESCRIPTION").value)
    assert out.status == "succeeded" and desc2.count("[按 Gmail 更新]") == 1


def test_update_event_require_single_refuses_series(setup):
    # Fails if: the caller assumes a one-off (expanded instance lacks recurrence_id) and require_single does not block ->
    # scope=series rewrites the whole recurring series
    ex, fake = setup
    before = fake.res[COL + "piano-1.ics"]
    out = go(ex, "calendar.update_event", {"uid": "piano-1", "location": "别处", "require_single": True}, "rs-1")
    assert out.status == "failed" and W.SINGLE_ONLY_MARK in out.message and fake.res[COL + "piano-1.ics"] == before


def test_update_event_require_single_refuses_rdate_and_override_resources(setup):
    # Fails if: require_single only checks RRULE — RDATE-only recurrences or resources with override events still get their
    # master edited as a one-off (changing the whole group)
    ex, fake = setup
    rdate = ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:gideon-rd\r\n"
             "DTSTART;TZID=America/Vancouver:20261202T093000\r\nDTEND;TZID=America/Vancouver:20261202T103000\r\n"
             "RDATE;TZID=America/Vancouver:20261209T093000\r\nSUMMARY:参观\r\nSEQUENCE:0\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
    fake.res[W.href_for("gideon-rd")] = ("r1", rdate)
    out = go(ex, "calendar.update_event", {"uid": "gideon-rd", "location": "别处", "require_single": True}, "rs-rd")
    assert out.status == "failed" and W.SINGLE_ONLY_MARK in out.message and fake.res[W.href_for("gideon-rd")] == ("r1", rdate)
    ov = rdate.replace("RDATE;TZID=America/Vancouver:20261209T093000\r\n", "").replace(
        "END:VCALENDAR", "BEGIN:VEVENT\r\nUID:gideon-rd\r\nRECURRENCE-ID;TZID=America/Vancouver:20261209T093000\r\n"
        "DTSTART;TZID=America/Vancouver:20261209T100000\r\nDTEND;TZID=America/Vancouver:20261209T110000\r\n"
        "SUMMARY:参观\r\nEND:VEVENT\r\nEND:VCALENDAR")
    fake.res[W.href_for("gideon-rd")] = ("r2", ov)
    out = go(ex, "calendar.update_event", {"uid": "gideon-rd", "location": "别处", "require_single": True}, "rs-ov")
    assert out.status == "failed" and W.SINGLE_ONLY_MARK in out.message


def test_notes_append_follows_overrides_and_crlf_does_not_break_lines():
    # Fails if: series notes_append is not applied to overrides that inherit the master note; or an appended CRLF leaves a
    # bare CR that breaks the DESCRIPTION line
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    text = (PIANO
            .replace("END:VCALENDAR", "BEGIN:VEVENT\r\nUID:piano-1\r\nRECURRENCE-ID;TZID=America/Vancouver:20261017T171500\r\n"
                     "DTSTART;TZID=America/Vancouver:20261017T180000\r\nDTEND;TZID=America/Vancouver:20261017T184500\r\n"
                     "SUMMARY:钢琴课\r\nDESCRIPTION:安排：到达\r\nEND:VEVENT\r\nEND:VCALENDAR"))
    out = I.parse(I.update_fields(text, {"notes_append": "改到 Maplewood\r\n带琴谱"}, now=now))
    descs = [I.unescape_text(e.get("DESCRIPTION").value) for e in out.events()]
    assert len(descs) == 2 and all(d.endswith("改到 Maplewood\n带琴谱") for d in descs)
    assert "\r" not in I.escape_text("a\r\nb\rc") and I.escape_text("a\r\nb\rc") == "a\\nb\\nc"
    assert W._fields({"notes_append": "x\r\ny"})["notes_append"] == "x\ny"


def test_update_event_expect_start_refuses_when_moved_since_read(setup):
    # Red if: the event was moved to another day between the caller's lookup and the PUT, yet the absolute start is still written by the old date and the new ETag lets it overwrite
    ex, fake = setup
    _put_single(fake, "gideon-one", "课", datetime(2026, 11, 5, 21, 15, tzinfo=timezone.utc))     # now at 11-05 13:15
    p = {"uid": "gideon-one", "start": "2026-10-31T14:30:00-07:00", "expect_start": "2026-10-31T14:15:00-07:00"}
    out = go(ex, "calendar.update_event", p, "es-1")
    assert out.status == "failed" and W.MOVED_MARK in out.message and fake.puts == 0
    ok = go(ex, "calendar.update_event", {"uid": "gideon-one", "title": "课改名", "expect_start": "2026-11-05T13:15:00-08:00"},
            "es-2")
    assert ok.status == "succeeded", ok.as_dict()


def test_update_event_expect_start_only_for_series_scope(setup):
    # Red if: expect_start with a single-occurrence range is silently ignored (the caller thinks it is protected)
    ex, fake = setup
    out = go(ex, "calendar.update_event", {"uid": "piano-1", "scope": "occurrence", "location": "x",
                                           "occurrence": "2026-10-17T17:15:00-07:00",
                                           "expect_start": "2026-10-17T17:15:00-07:00"}, "es-3")
    assert out.status == "failed" and "expect_start" in out.message and fake.puts == 0


def test_update_event_expect_start_accepts_unmoved_floating_time(setup):
    # Red if: a floating DTSTART (no timezone) is compared directly with the offset value read back, never equal → refused although not moved
    ex, fake = setup
    fake.res[W.href_for("gideon-float")] = ("f1", (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//x//EN\r\nBEGIN:VEVENT\r\nUID:gideon-float\r\n"
        "DTSTART:20261031T141500\r\nDTEND:20261031T150000\r\nSUMMARY:课\r\nSEQUENCE:0\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"))
    out = go(ex, "calendar.update_event", {"uid": "gideon-float", "location": "别处",
                                           "expect_start": "2026-10-31T14:15:00-07:00"}, "es-4")
    assert out.status == "succeeded", out.as_dict()


def test_update_event_expect_start_in_the_repeated_dst_hour(setup):
    # Red if: in the repeated fall-back hour, ZoneInfo and fixed-offset times never compare equal → refused although not moved
    ex, fake = setup
    fake.res[W.href_for("gideon-fold")] = ("f1", (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//x//EN\r\nBEGIN:VEVENT\r\nUID:gideon-fold\r\n"
        "DTSTART;TZID=America/New_York:20261101T013000\r\nDTEND;TZID=America/New_York:20261101T023000\r\n"
        "SUMMARY:课\r\nSEQUENCE:0\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"))
    out = go(ex, "calendar.update_event", {"uid": "gideon-fold", "location": "别处",
                                           "expect_start": "2026-11-01T01:30:00-04:00"}, "es-5")
    assert out.status == "succeeded", out.as_dict()
