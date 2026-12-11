# -*- coding: utf-8 -*-
"""Replace the stale VTIMEZONE embedded in calendar resources (calendar.fix_timezone) + audit (calendar.audit_timezone).
Pure functions of connectors.vtimezone + end-to-end through the executor (in-memory fake CalDAV, reusing
test_calendar_write.FakeCalDAV). Event titles in fixtures are Chinese by design."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from gideon import config as C
from gideon.connectors import calendar_write as W
from gideon.connectors import ics as I
from gideon.connectors import vtimezone as V
from gideon.core.executor import Executor
from gideon.core.store import Store
from tests.test_calendar_write import COL, FakeCalDAV, ROOT, VAN, go, write_caps_enabled

# The CalDAV password in the secrets table is replaced with a fake value (fixture in conftest)
pytestmark = pytest.mark.usefixtures("fake_caldav_pw")

UTC = timezone.utc

# Stale block as embedded in a real resource (fetched read-only from iCloud): last STANDARD rule = fall back to -0800 on the first Sunday of November every year
OLD_BLOCK = (
    'BEGIN:VTIMEZONE\n'
    'TZID:America/Vancouver\n'
    'X-LIC-LOCATION:America/Vancouver\n'
    'BEGIN:STANDARD\n'
    'DTSTART:18840101T000000\n'
    'RDATE:18840101T000000\n'
    'TZNAME:PST\n'
    'TZOFFSETFROM:-081228\n'
    'TZOFFSETTO:-0800\n'
    'END:STANDARD\n'
    'BEGIN:DAYLIGHT\n'
    'DTSTART:19180414T020000\n'
    'RDATE:19180414T020000\n'
    'TZNAME:PDT\n'
    'TZOFFSETFROM:-0800\n'
    'TZOFFSETTO:-0700\n'
    'END:DAYLIGHT\n'
    'BEGIN:STANDARD\n'
    'DTSTART:19181027T020000\n'
    'RDATE:19181027T020000\n'
    'RDATE:19450930T020000\n'
    'RDATE:19461013T020000\n'
    'TZNAME:PST\n'
    'TZOFFSETFROM:-0700\n'
    'TZOFFSETTO:-0800\n'
    'END:STANDARD\n'
    'BEGIN:DAYLIGHT\n'
    'DTSTART:19420209T020000\n'
    'RDATE:19420209T020000\n'
    'TZNAME:PWT\n'
    'TZOFFSETFROM:-0800\n'
    'TZOFFSETTO:-0700\n'
    'END:DAYLIGHT\n'
    'BEGIN:DAYLIGHT\n'
    'DTSTART:19450814T160000\n'
    'RDATE:19450814T160000\n'
    'TZNAME:PPT\n'
    'TZOFFSETFROM:-0700\n'
    'TZOFFSETTO:-0700\n'
    'END:DAYLIGHT\n'
    'BEGIN:DAYLIGHT\n'
    'DTSTART:19460428T020000\n'
    'RRULE:FREQ=YEARLY;UNTIL=19860427T100000Z;BYMONTH=4;BYDAY=-1SU\n'
    'TZNAME:PDT\n'
    'TZOFFSETFROM:-0800\n'
    'TZOFFSETTO:-0700\n'
    'END:DAYLIGHT\n'
    'BEGIN:STANDARD\n'
    'DTSTART:19470928T020000\n'
    'RRULE:FREQ=YEARLY;UNTIL=19610924T090000Z;BYMONTH=9;BYDAY=-1SU\n'
    'TZNAME:PST\n'
    'TZOFFSETFROM:-0700\n'
    'TZOFFSETTO:-0800\n'
    'END:STANDARD\n'
    'BEGIN:STANDARD\n'
    'DTSTART:19621028T020000\n'
    'RRULE:FREQ=YEARLY;UNTIL=19861026T090000Z;BYMONTH=10;BYDAY=-1SU\n'
    'TZNAME:PST\n'
    'TZOFFSETFROM:-0700\n'
    'TZOFFSETTO:-0800\n'
    'END:STANDARD\n'
    'BEGIN:STANDARD\n'
    'DTSTART:19870101T000000\n'
    'RDATE:19870101T000000\n'
    'TZNAME:PST\n'
    'TZOFFSETFROM:-0800\n'
    'TZOFFSETTO:-0800\n'
    'END:STANDARD\n'
    'BEGIN:DAYLIGHT\n'
    'DTSTART:19870405T020000\n'
    'RRULE:FREQ=YEARLY;UNTIL=20060402T100000Z;BYMONTH=4;BYDAY=1SU\n'
    'TZNAME:PDT\n'
    'TZOFFSETFROM:-0800\n'
    'TZOFFSETTO:-0700\n'
    'END:DAYLIGHT\n'
    'BEGIN:STANDARD\n'
    'DTSTART:19871025T020000\n'
    'RRULE:FREQ=YEARLY;UNTIL=20061029T090000Z;BYMONTH=10;BYDAY=-1SU\n'
    'TZNAME:PST\n'
    'TZOFFSETFROM:-0700\n'
    'TZOFFSETTO:-0800\n'
    'END:STANDARD\n'
    'BEGIN:DAYLIGHT\n'
    'DTSTART:20070311T020000\n'
    'RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU\n'
    'TZNAME:PDT\n'
    'TZOFFSETFROM:-0800\n'
    'TZOFFSETTO:-0700\n'
    'END:DAYLIGHT\n'
    'BEGIN:STANDARD\n'
    'DTSTART:20071104T020000\n'
    'RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU\n'
    'TZNAME:PST\n'
    'TZOFFSETFROM:-0700\n'
    'TZOFFSETTO:-0800\n'
    'END:STANDARD\n'
    'END:VTIMEZONE\n'
)

PIANO_OLD = (
    "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//Family Calendar Migration//Home Assistant//EN\n"
    "BEGIN:VEVENT\nSUMMARY:钢琴课\nDTSTART;TZID=America/Vancouver:20260912T171500\n"
    "DTEND;TZID=America/Vancouver:20260912T174500\nDTSTAMP:20261012T191426Z\nUID:piano-old\nSEQUENCE:2\n"
    "RRULE:FREQ=WEEKLY\nEXDATE;TZID=America/Vancouver:20261010T171500\n"
    "DESCRIPTION:安排：到达\\n本周末旅行\nX-HA-GOOGLE-EVENT-ID:_651jagi3652j6b9m8kr3eb9k6h0j0b9o6l1j2b9l60o30h238d1\n"
    " 3gchk6o\nBEGIN:VALARM\nACTION:DISPLAY\nTRIGGER:-PT10M\nDESCRIPTION:x\nEND:VALARM\nEND:VEVENT\n"
    "BEGIN:VEVENT\nUID:piano-old\nRECURRENCE-ID;TZID=America/Vancouver:20261017T171500\n"
    "DTSTART:20261017T200000Z\nDTEND:20261017T203000Z\nSUMMARY:钢琴课(改期)\nEND:VEVENT\n"
    + OLD_BLOCK + "\nEND:VCALENDAR\n")

ONE_OFF_OLD = (
    "BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\nUID:oneoff\nSUMMARY:打疫苗\n"
    "DTSTART;TZID=America/Vancouver:20261021T151000\nDTEND;TZID=America/Vancouver:20261021T161000\nEND:VEVENT\n"
    + OLD_BLOCK + "\nEND:VCALENDAR\n")

P = COL + "piano-old.ics"


def utc(y, m, d, h=0, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=UTC)


def old_comp():
    (_m, c), = V.blocks(PIANO_OLD)
    return c


# ---------- pure functions ----------

def test_generated_vtimezone_matches_zoneinfo_offsets_everywhere():
    # Red if: the generator misses an offset change / flips an offset sign / writes -0800 back after 2026-11
    new = V.generate("America/Vancouver")
    z = ZoneInfo("America/Vancouver")
    t = utc(2000, 1, 1)
    while t < utc(2035, 1, 1):
        assert V.offset_at(new, t) == t.astimezone(z).utcoffset(), t
        t += timedelta(days=2, hours=7, minutes=13)
    assert V.offset_at(new, utc(2026, 11, 5, 20)) == timedelta(hours=-7)
    assert V.offset_at(new, utc(2027, 1, 15, 20)) == timedelta(hours=-7)


def test_old_and_new_vtimezone_identical_before_2026_11_01_and_differ_after():
    # Red if: the new block changes historical offsets (only after 2026-11-01 may differ); or the evaluator misses the old block's November fallback
    old, new = old_comp(), V.generate("America/Vancouver")
    assert V.first_divergence(old, new, utc(2000, 1, 1), utc(2026, 11, 1, 8, 59)) is None
    assert V.first_divergence(old, new, utc(2000, 1, 1), utc(2050, 1, 1)) == utc(2026, 11, 1, 9)
    assert V.offset_at(old, utc(2026, 11, 2, 15)) == timedelta(hours=-8)       # old block: -0800 from 11-02 (HA 1 hour late)
    assert V.offset_at(old, utc(2026, 10, 31, 15)) == timedelta(hours=-7)


def test_evaluator_refuses_rules_it_does_not_understand():
    # Red if: an unrecognized RRULE passes silently as "no rule" (must raise; callers treat it as cannot-judge)
    odd = I.parse("BEGIN:VCALENDAR\nBEGIN:VTIMEZONE\nTZID:X/Y\nBEGIN:STANDARD\nDTSTART:20070101T000000\n"
                  "RRULE:FREQ=MONTHLY\nTZNAME:A\nTZOFFSETFROM:+0000\nTZOFFSETTO:+0100\nEND:STANDARD\n"
                  "END:VTIMEZONE\nEND:VCALENDAR\n").children[0]
    with pytest.raises(ValueError):
        V.offset_at(odd, utc(2026, 1, 1))


def test_replace_vtimezone_touches_only_the_block_bytes():
    # Red if: the replacement reorders / refolds / changes VEVENT bytes
    new = V.generate("America/Vancouver")
    out = V.replace_vtimezone(PIANO_OLD, "America/Vancouver", new)
    a = PIANO_OLD.index("BEGIN:VTIMEZONE")
    assert out.startswith(PIANO_OLD[:a]) and out.endswith("END:VCALENDAR\n")
    assert "\r" not in out                                           # original uses LF, so the new block does too
    assert I.events_digest(out) == I.events_digest(PIANO_OLD)
    assert V.first_divergence(V.blocks(out)[0][1], new, utc(2000, 1, 1), utc(2050, 1, 1)) is None
    with pytest.raises(ValueError):
        V.replace_vtimezone(PIANO_OLD, "Europe/London", new)


def test_events_digest_ignores_fold_and_order_but_catches_alarm_and_rrule_change():
    # Red if: the digest ignores VALARM / RRULE / EXDATE changes, or is tripped by folding differences
    base = I.events_digest(PIANO_OLD)
    assert I.events_digest(PIANO_OLD.replace("\n", "\r\n")) == base
    assert I.events_digest(PIANO_OLD.replace("RRULE:FREQ=WEEKLY", "RRULE:FREQ=WEEKLY;UNTIL=20270101T000000Z")) != base
    assert I.events_digest(PIANO_OLD.replace("TRIGGER:-PT10M", "TRIGGER:-PT5M")) != base
    assert I.events_digest(PIANO_OLD.replace("BEGIN:VALARM", "BEGIN:VALARM2").replace("END:VALARM", "END:VALARM2")) != base


# ---------- end to end ----------

@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "America/Vancouver")
    fake = FakeCalDAV()
    fake.res = {P: ("e1", PIANO_OLD), COL + "oneoff.ics": ("o1", ONE_OFF_OLD)}
    reg = C.load(write_caps_enabled(tmp_path))
    ex = Executor(reg, Store(tmp_path / "g.db"), run=fake.run, lock_dir=tmp_path / "l",
                  now=lambda: datetime(2026, 10, 20, 9, 0, tzinfo=VAN))
    return ex, fake


def test_fix_timezone_replaces_only_vtimezone_with_if_match_and_reads_back(env):
    # Red if: any VEVENT change (UID/DTSTART/RRULE/EXDATE/RECURRENCE-ID override/VALARM); PUT without If-Match; new block not saved
    ex, fake = env
    before = I.parse(PIANO_OLD).events()
    out = go(ex, "calendar.fix_timezone", {"uid": "piano-old"}, "fz-1")
    assert out.status == "succeeded", out.as_dict()
    assert fake.puts == 1
    text = fake.res[P][1]
    after = I.parse(text).events()
    assert [e.props for e in after] == [e.props for e in before]                      # every property identical (incl. X-)
    assert [[c.props for c in e.children] for e in after] == [[c.props for c in e.children] for e in before]
    assert I.has_alarm(text)                                                          # the original VALARM is still there, nothing more or less
    assert V.first_divergence(V.blocks(text)[0][1], V.generate("America/Vancouver"), utc(2000, 1, 1), utc(2050, 1, 1)) is None
    assert out.receipt.result["changed"] is True and out.receipt.result["diverged_at"].startswith("2026-11-01T09:00")


def test_fix_timezone_stops_on_412_and_does_not_overwrite(env):
    # Red if: writes despite an ETag mismatch
    ex, fake = env
    fake.res[P] = ("e-changed-meanwhile", PIANO_OLD)
    fake.fail_next_put_with = 412
    out = go(ex, "calendar.fix_timezone", {"uid": "piano-old"}, "fz-412")
    assert out.status == "failed" and fake.puts == 0 and fake.res[P][1] == PIANO_OLD


def test_fix_timezone_is_noop_when_block_already_correct(env):
    # Red if: PUTs again when the new block is already there (one more change notification to Sam); a replayed request_id also writes only once
    ex, fake = env
    assert go(ex, "calendar.fix_timezone", {"uid": "piano-old"}, "fz-a").status == "succeeded"
    again = go(ex, "calendar.fix_timezone", {"uid": "piano-old"}, "fz-b")
    assert again.status == "succeeded" and again.receipt.result["changed"] is False and fake.puts == 1
    assert go(ex, "calendar.fix_timezone", {"uid": "piano-old"}, "fz-a").receipt.replayed and fake.puts == 1


def test_fix_timezone_refuses_when_history_would_change(env):
    # Red if: replaces even though old and new blocks disagree on past occurrences (would rewrite history)
    ex, fake = env
    wrong = V.render(V.generate("America/Toronto"), "\n").replace("TZID:America/Toronto", "TZID:America/Vancouver")
    fake.res[P] = ("e1", PIANO_OLD.replace(OLD_BLOCK, wrong.rstrip("\n")))
    out = go(ex, "calendar.fix_timezone", {"uid": "piano-old"}, "fz-hist")
    assert out.status == "failed" and "历史" in out.message and fake.puts == 0


def test_fix_timezone_unknown_uid_fails_before_effect(env):
    ex, fake = env
    out = go(ex, "calendar.fix_timezone", {"uid": "nope"}, "fz-nouid")
    assert out.status == "failed" and fake.puts == 0


def test_fix_timezone_readback_mismatch_is_not_succeeded(env):
    # Red if: iCloud did not keep the new block (reverted to the old one) yet succeeded is recorded
    ex, fake = env
    orig = fake.run

    def sneaky(argv, input=None, timeout=60):
        rc, out, err = orig(argv, input=input, timeout=timeout)
        if fake.puts == 1:
            fake.res[P] = (fake.res[P][0], PIANO_OLD)          # server reverts the VTIMEZONE
        return rc, out, err
    ex.run = sneaky
    out = go(ex, "calendar.fix_timezone", {"uid": "piano-old"}, "fz-sneak")
    assert out.status != "succeeded"


def test_audit_timezone_lists_affected_series_and_ignores_harmless_single_event(env):
    # Red if: a recurring series with the stale block is missed; or a "single event before the divergence point" is flagged (daily false alarms)
    ex, fake = env
    out = go(ex, "calendar.audit_timezone", {}, "au-1")
    r = out.receipt.result
    assert out.status == "succeeded"
    assert [m["uid"] for m in r["mismatched"]] == ["piano-old"] and r["harmless_single_events"] == 1
    assert r["mismatched"][0]["diverges_at"].startswith("2026-11-01T09:00")
    assert (r["mismatched"][0]["embedded_offset"], r["mismatched"][0]["tzdata_offset"]) == ("-0800", "-0700")
    go(ex, "calendar.fix_timezone", {"uid": "piano-old"}, "fz-au")
    assert go(ex, "calendar.audit_timezone", {}, "au-2").receipt.result["mismatched"] == []


def test_fix_and_audit_registered_and_write_stays_disabled_until_live_acceptance():
    # Red if: the write capability is enabled without on-device verification (verified)
    reg = C.load(ROOT / "config")
    w, a = reg.capability("calendar.fix_timezone"), reg.capability("calendar.audit_timezone")
    assert w.kind == "write" and w.verify and (w.status == "disabled" or w.verified)
    assert a.kind == "read"


# ---------- bl-5046f3c3:calendar.to_utc ----------

HOME = ZoneInfo("America/Vancouver")


def test_to_utc_converts_all_time_props_and_keeps_every_other_field(env):
    # Red if: EXDATE / RECURRENCE-ID / override times are missed, offsets are wrong, or SUMMARY/DESCRIPTION/VALARM/RRULE/UID change
    ex, fake = env
    before = I.parse(PIANO_OLD).events()
    out = go(ex, "calendar.to_utc", {"uid": "piano-old"}, "u-1")
    assert out.status == "succeeded", out.as_dict()
    assert fake.puts == 1
    text = fake.res[P][1]
    assert "TZID" not in text and "VTIMEZONE" not in text                       # no longer depends on VTIMEZONE
    m, ov = I.parse(text).events()
    assert m.get("DTSTART").value == "20260913T001500Z" and m.get("DTEND").value == "20260913T004500Z"
    assert m.get("EXDATE").value == "20261011T001500Z"                           # 17:15 PDT (-07:00) = next day 00:15Z
    assert ov.get("RECURRENCE-ID").value == "20261018T001500Z"
    assert ov.get("DTSTART").value == "20261017T200000Z"                         # already UTC, untouched
    for a, b in zip(before, (m, ov)):
        for name in ("UID", "SUMMARY", "DESCRIPTION", "RRULE", "SEQUENCE", "DTSTAMP", "X-HA-GOOGLE-EVENT-ID"):
            assert (a.get(name).value if a.get(name) else None) == (b.get(name).value if b.get(name) else None), name
    assert I.has_alarm(text) and [c.props for c in m.children] == [c.props for c in before[0].children]
    assert I.events_digest(text) != I.events_digest(PIANO_OLD)                    # time notation did change
    assert W.utc_digest(text, HOME) == W.utc_digest(PIANO_OLD, HOME)              # but instants and all other fields match
    assert out.receipt.result["changed"] is True


def test_to_utc_instants_are_minus_seven_all_year_incl_november():
    # Red if: converted UTC instants differ from the original TZID local times (tzdata -07:00 year-round)
    for naive in ("20261107T171500", "20261010T171500", "20270101T080000"):
        got, _ = W._convert_value(naive, HOME)
        loc = datetime.strptime(naive, "%Y%m%dT%H%M%S").replace(tzinfo=HOME)
        assert got == loc.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
        assert loc.utcoffset() == timedelta(hours=-7)


def test_to_utc_sends_if_match_stops_on_412_and_is_idempotent(env):
    # Red if: writes despite an ETag mismatch; PUTs again when already UTC (one more notification to Sam)
    ex, fake = env
    fake.res[P] = ("e-changed", PIANO_OLD)
    fake.fail_next_put_with = 412
    out = go(ex, "calendar.to_utc", {"uid": "piano-old"}, "u-412")
    assert out.status == "failed" and fake.puts == 0 and fake.res[P][1] == PIANO_OLD
    fake.res[P] = ("e1", PIANO_OLD)
    assert go(ex, "calendar.to_utc", {"uid": "piano-old"}, "u-a").status == "succeeded"
    again = go(ex, "calendar.to_utc", {"uid": "piano-old"}, "u-b")
    assert again.status == "succeeded" and again.receipt.result["changed"] is False and fake.puts == 1


def test_to_utc_refuses_history_before_last_offset_change(env):
    # Red if: DTSTART / EXDATE before 2026-03-08 (then -08:00) are converted too, rewriting history
    ex, fake = env
    fake.res[P] = ("e1", PIANO_OLD.replace("20260912T171500", "20260105T171500"))
    out = go(ex, "calendar.to_utc", {"uid": "piano-old"}, "u-hist")
    assert out.status == "failed" and "换时" in out.message and fake.puts == 0
    fake.res[P] = ("e1", PIANO_OLD.replace("EXDATE;TZID=America/Vancouver:20261010T171500",
                                           "EXDATE;TZID=America/Vancouver:20260105T171500"))
    assert go(ex, "calendar.to_utc", {"uid": "piano-old"}, "u-hist2").status == "failed"
    assert fake.puts == 0


def test_to_utc_byday_rule_crossing_utc_midnight_is_refused_but_early_clock_is_fine(env):
    # Red if: a BYDAY series at local 17:15 + 7h crosses UTC midnight (Monday becomes Tuesday) and is still converted; or a non-crossing one is wrongly rejected
    ex, fake = env
    late = PIANO_OLD.replace("RRULE:FREQ=WEEKLY", "RRULE:FREQ=WEEKLY;BYDAY=MO,TU")
    fake.res[P] = ("e1", late)
    out = go(ex, "calendar.to_utc", {"uid": "piano-old"}, "u-late")
    assert out.status == "failed" and "跨日" in out.message and fake.puts == 0
    early = late.replace("T171500", "T081500").replace("T174500", "T084500")
    fake.res[P] = ("e1", early)
    assert go(ex, "calendar.to_utc", {"uid": "piano-old"}, "u-early").status == "succeeded"
    assert "BYDAY=MO,TU" in fake.res[P][1] and "DTSTART:20260912T151500Z" in fake.res[P][1]


def test_to_utc_refuses_foreign_tzid_floating_time_and_local_until():
    # Red if: another TZID / floating time / local UNTIL is silently converted as the home zone
    base = "BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:x\n{}\nEND:VEVENT\nEND:VCALENDAR\n"
    for body in ("DTSTART;TZID=Europe/London:20261012T101500",
                 "DTSTART;TZID=America/Vancouver:20261012T101500\nEXDATE:20261019T101500",
                 "DTSTART;TZID=America/Vancouver:20261012T101500\nRRULE:FREQ=WEEKLY;UNTIL=20270101T000000"):
        with pytest.raises(ValueError):
            W.to_utc_text(base.format(body), HOME)
    ok = W.to_utc_text(base.format("DTSTART;TZID=America/Vancouver:20261012T101500\n"
                                   "RRULE:FREQ=WEEKLY;UNTIL=20270101T000000Z"), HOME)
    assert "DTSTART:20261012T171500Z" in ok and "UNTIL=20270101T000000Z" in ok


def test_to_utc_readback_with_tzid_again_is_not_succeeded(env):
    # Red if: iCloud reads back with TZID again (reverted to local time, as seen on the real device) yet succeeded is recorded
    ex, fake = env
    orig = fake.run

    def sneaky(argv, input=None, timeout=60):
        rc, out, err = orig(argv, input=input, timeout=timeout)
        if fake.puts == 1:
            fake.res[P] = (fake.res[P][0], PIANO_OLD)
        return rc, out, err
    ex.run = sneaky
    out = go(ex, "calendar.to_utc", {"uid": "piano-old"}, "u-sneak")
    assert out.status != "succeeded"


def test_audit_ignores_utc_series_even_with_leftover_old_block_but_flags_tz_series(env):
    # Red if: a UTC series (even with a leftover stale VTIMEZONE) is flagged; or a TZID + stale-block series is missed
    ex, fake = env
    assert go(ex, "calendar.audit_timezone", {}, "au-before").receipt.result["mismatched"] != []
    go(ex, "calendar.to_utc", {"uid": "piano-old"}, "u-au")
    utc_text = fake.res[P][1]
    fake.res[P] = ("e9", utc_text.replace("END:VCALENDAR", OLD_BLOCK + "END:VCALENDAR"))      # iCloud leaves the stale block behind
    assert go(ex, "calendar.audit_timezone", {}, "au-utc").receipt.result["mismatched"] == []
    fake.res[P] = ("e10", PIANO_OLD)                                                            # reverted to TZID + stale block
    assert len(go(ex, "calendar.audit_timezone", {}, "au-back").receipt.result["mismatched"]) == 1


def test_to_utc_registered_as_write_with_verify():
    c = C.load(ROOT / "config").capability("calendar.to_utc")
    assert c.kind == "write" and c.verify and c.handler
