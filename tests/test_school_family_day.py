# -*- coding: utf-8 -*-
"""School family days written to the family calendar automatically: code recognizes keyword + date and writes an
all-day event through the real executor's calendar.create_event (fake CalDAV); request_id = school + date, so
multiple sources / replays write once. Each test's failure condition is in its comment. No network.
Chinese inputs / push lines below are the product's family-facing I/O (Chinese by design)."""
from __future__ import annotations

import importlib.util
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from gideon import school_family_day as F
from gideon.connectors import calendar_write as CW
from gideon.connectors import ics as I
from gideon import config as C
from gideon.core.executor import Executor
from gideon.core.store import Store
from tests.test_calendar_write import FakeCalDAV, write_caps_enabled

pytestmark = pytest.mark.usefixtures("fake_caldav_pw")
VAN = ZoneInfo("America/Vancouver")
ROOT = Path(__file__).resolve().parents[1]
TODAY = date(2026, 11, 8)

# K2 November class newsletter fixture: message body + PDF text extraction (layout preserved; fictional names)
K2_MSG = ("Claire Morgan | Nov 7, 2026 1:30 PM\n\nHello K2 Families, \n\nOur November newsletter is now ready! Please take a few "
          "minutes to read through the highlights from this month, including our Remembrance Day activities, our first family "
          "morning, meeting our Grade 4 buddies, the letter sounds and heart words we are learning, and special dates/reminders.\n\n"
          "Many blessings, \n\nMs. Morgan\n\n")
K2_PDF = ("[PDF 附件 9094bee0-f62f-4eaf-986b-a0627a0c5664.pdf]\nIn November, we created\nbeautiful red poppy art to\n"
          "remember Remembrance Day.\nK2      November 2026\nCLASS   NEWSLETTER\nArt with Mrs Morgan \nFamily Morning\n"
          "Our first family morning was a\nwonderful success! We\nwarmly welcome parents to\nattend these special mornings\n"
          "K2      November 2026\nCLASS   NEWSLETTER\nUpcoming Events\nHero Day: November 13th\nFamily Morning: Nov. 25th\n"
          "K Hearing Screening: Nov.\n26th\nPro-D Days: November 27\nand 30  \nth\nth\nMaplewood Village Museum:\nDec. 2nd\n"
          "Grade 4 Buddies!\nHome Practice")
K2_SUMMARY = {"title": "K2 班 11 月通讯", "summary": "K2 老师发出 11 月班级通讯。", "todo": ["可安排参加 11-25 的 Family Morning"],
              "deadline": "2026-11-13",
              "calendar": "建议加日历:11-10(周二)poppy Moment of Silence;11-13 Hero Day;11-25 Family Morning;11-26 K Hearing "
                          "Screening;11-27 与 11-30 Pro-D Days;12-02 Maplewood Village Museum 出行。"}


@pytest.fixture
def cal(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "America/Vancouver")
    fake = FakeCalDAV()
    store = Store(tmp_path / "g.db")
    ex = Executor(C.load(write_caps_enabled(tmp_path)), store, run=fake.run, lock_dir=tmp_path / "l",
                  now=lambda: datetime(2026, 11, 8, 9, 0, tzinfo=VAN))

    def execute(cap, params, rid):
        return ex.execute(cap, params, principal_kind="cli", principal_id="alex", request_id=rid)
    return SimpleNamespace(fake=fake, store=store, execute=execute)


def family_events(fake):
    out = []
    for href, (_, text) in fake.res.items():
        ev = I.master(I.parse(text))
        if I.unescape_text(ev.get("SUMMARY").value) == F.TITLE:
            out.append((href, I.parse_when(ev.get("DTSTART"))))
    return out


# ---------------------------------------------------------------- recognition: code keyword + date

@pytest.mark.parametrize("text,today,want", [
    ("Family Morning: Nov. 25th", TODAY, [date(2026, 11, 25)]),
    ("Family Morning (8:10am to 8:25am) will be on Thursday, December 10th.", TODAY, [date(2026, 12, 10)]),
    ("Family Wednesday on December 9th will be moved to Thursday, December 10th.", TODAY, [date(2026, 12, 10)]),
    ("Nov 25 – Family Morning", TODAY, [date(2026, 11, 25)]),
    ("家庭日:11月25日", TODAY, [date(2026, 11, 25)]),
    ("Family Fun Day is on 2027-05-08", TODAY, [date(2027, 5, 8)]),
    ("Family Morning:\n Jan. 13th", TODAY, [date(2027, 1, 13)]),                 # year rollover: no year -> nearest future date
    ("Hero Day 11/13, Family Morning 11/25, K Hearing 11/26", TODAY, [date(2026, 11, 25)]),
    ("Family Morning on Nov 25 is postponed to Dec 2nd", TODAY, [date(2026, 12, 2)]),
])
def test_detect_keyword_date_forms(text, today, want):
    # Fails if: only one layout (colon) is recognized, or line-wrapped / weekday-prefixed / rescheduled / Chinese dates fail, or a neighbouring list entry's date is taken
    assert F.detect(text, today) == want


@pytest.mark.parametrize("text", [
    "Hero Day: November 13th\nK Hearing Screening: Nov. 26th\nGrandparents Day: Dec 10",   # not a family day -> suggestion only
    "Our first family morning was a wonderful success!",                                  # keyword without date
    "Family Day - Mon, February 15th (no school)",                                        # BC statutory Family Day, not a school family day
    "Thank you for joining us for Family Morning on Oct 29th",                            # in the past
    "Family Day on November 25 is cancelled",                                             # cancelled
    "Family Morning: Nov. 25th (CANCELLED)",
    "家庭日 11月25日 取消",
    "Family Morning on Nov 25 has been postponed",                                        # postponed without a new date
])
def test_detect_rejects_non_family_or_unusable(text):
    # Fails if: other dates (Hero Day / hearing screening) are written as family days; statutory holidays / past days are written
    assert F.detect(text, TODAY) == []


def test_cancelled_in_raw_never_falls_back_to_model_dates():
    # Fails if: the source says cancelled (date filtered out) but we fall back to the model summary date and write it
    assert F.detect("Family Day on November 25 is cancelled", TODAY, model_text="11-25 Family Day") == []
    assert F.detect("Family Morning is cancelled this month", TODAY, model_text="11-25 Family Morning") == []


def test_model_dates_only_used_when_raw_has_keyword():
    # Fails if: a family day only the model mentions is written; or the model date is unused when the source has the keyword but no date
    assert F.detect("Hero Day next week", TODAY, model_text="11-25 Family Morning") == []
    assert F.detect("our first family morning was great", TODAY, model_text="11-25 Family Morning") == [date(2026, 11, 25)]


def test_k2_newsletter_detects_only_nov_25():
    # Fails if: the K2 newsletter yields dates other than 11-25 (11/13 Hero Day, 11/26 hearing screening, 11/27/30, 12/2) or misses 11-25
    assert F.detect(K2_MSG + K2_PDF, TODAY, model_text=K2_SUMMARY["calendar"]) == [date(2026, 11, 25)]


def test_drop_from_suggestion_keeps_other_dates():
    # Fails if: removing the family-day item swallows other suggested dates, or the family day stays in the "add to calendar (not auto-written)" line
    s = F.drop_from_suggestion(K2_SUMMARY["calendar"])
    assert "Family Morning" not in s and "11-13 Hero Day" in s and "11-26 K Hearing" in s and "12-02" in s
    # Fails if: a remaining suggestion without digits is dropped; or a lone lead-in phrase is not cleared
    assert F.drop_from_suggestion("Family Day Nov 25;带雨伞") == "带雨伞"
    assert F.drop_from_suggestion("建议加日历:11-25 Family Morning") == ""


# ---------------------------------------------------------------- write: idempotent + read-back (real executor + fake CalDAV)

def test_write_all_day_once_across_sources_and_replays(cal):
    # Fails if: the same day from Klasso / Gmail / EXS writes multiple events; request_id isn't school + date; a timed event is written; no read-back
    a = F.apply(K2_MSG + K2_PDF, TODAY, execute=cal.execute, get=cal.store.get)
    assert [(r.day, r.status) for r in a] == [(date(2026, 11, 25), "succeeded")]
    b = F.apply("EXS: Family Morning: Wednesday, November 25th", TODAY, execute=cal.execute, get=cal.store.get)   # another source
    c = F.apply(K2_MSG + K2_PDF, TODAY, execute=cal.execute, get=cal.store.get)                                 # replay
    assert [r.status for r in b + c] == ["replayed", "replayed"]
    assert family_events(cal.fake) == [(CW.href_for("gideon-school-familyday-exs-20261125"), date(2026, 11, 25))]
    assert cal.fake.puts == 1
    rec = cal.store.get("school-familyday-exs-20261125")
    assert rec.status == "succeeded" and rec.verify["readback"] == "ok"
    added, bad = F.lines(a)
    assert added.startswith("已加日历:2026-11-25") and "全天" in added and not bad


def test_failed_before_effect_retries_with_next_id_unknown_never(cal):
    # Fails if: after an iCloud rejection (pre-side-effect failure) the same request_id replays failed forever so the
    # next source can't write either; or unknown results are rewritten with a new id (possible duplicate)
    cal.fake.fail_next_put_with = 500
    a = F.apply("Family Morning: Nov. 25th", TODAY, execute=cal.execute, get=cal.store.get)
    assert a[0].status == "failed" and "没写成" in F.lines(a)[1]
    b = F.apply("Family Morning: Nov. 25th", TODAY, execute=cal.execute, get=cal.store.get)
    assert b[0].status == "succeeded" and cal.store.get("school-familyday-exs-20261125-r2").status == "succeeded"
    assert len(family_events(cal.fake)) == 1
    assert F._pick_rid(date(2026, 11, 25), lambda rid: SimpleNamespace(status="unknown", error="")) == "school-familyday-exs-20261125"


def test_existing_same_title_counts_as_added_not_failed(cal):
    # Fails if: a manual same-name event that day makes the push say "not written", or a new id bypasses the duplicate check
    I_text = I.new_event(uid="manual-1", summary=F.TITLE, start=date(2026, 11, 25), end=date(2026, 11, 26),
                         now=datetime(2026, 11, 1, tzinfo=VAN))
    cal.fake.res[CW.collection_path() + "manual-1.ics"] = ("m1", I_text)
    a = F.apply("Family Morning: Nov. 25th", TODAY, execute=cal.execute, get=cal.store.get)
    b = F.apply("Family Morning: Nov. 25th", TODAY, execute=cal.execute, get=cal.store.get)
    assert [r.status for r in a + b] == ["exists", "exists"] and cal.fake.puts == 0
    assert cal.store.get("school-familyday-exs-20261125-r2") is None          # duplicate hit: don't switch ids and hit it again
    assert "日历里已有" in F.lines(a)[0]


def _manual(cal, uid, start, end, title=F.TITLE):
    text = I.new_event(uid=uid, summary=title, start=start, end=end, now=datetime(2026, 11, 1, tzinfo=VAN))
    cal.fake.res[CW.collection_path() + f"{uid}.ics"] = (uid, text)


def test_adjacent_day_same_title_does_not_block_family_day(cal):
    # Fails if: the duplicate check still looks at adjacent days, so an 11-24 family day (pre-reschedule / first of two
    # days) blocks 11-25 and is reported as existing; or a same-name timed (not all-day) event counts as existing
    _manual(cal, "manual-24", date(2026, 11, 24), date(2026, 11, 25))
    _manual(cal, "manual-25-timed", datetime(2026, 11, 25, 8, 10, tzinfo=VAN), datetime(2026, 11, 25, 8, 25, tzinfo=VAN))
    a = F.apply("Family Morning: Nov. 25th", TODAY, execute=cal.execute, get=cal.store.get)
    assert [r.status for r in a] == ["succeeded"] and cal.fake.puts == 1
    assert (CW.href_for("gideon-school-familyday-exs-20261125"), date(2026, 11, 25)) in family_events(cal.fake)
    assert "日历里已有" not in F.lines(a)[0]


def test_consecutive_family_days_both_written(cal):
    # Fails if: on two consecutive family days, the second is blocked by the first (just written by us) as a near-duplicate
    a = F.apply("Family Morning: Nov. 25th", TODAY, execute=cal.execute, get=cal.store.get)
    b = F.apply("Family Morning: Nov. 26th", TODAY, execute=cal.execute, get=cal.store.get)
    assert [r.status for r in a + b] == ["succeeded", "succeeded"] and cal.fake.puts == 2
    assert sorted(d for _, d in family_events(cal.fake)) == [date(2026, 11, 25), date(2026, 11, 26)]


def test_old_nearby_dup_receipt_is_retried_not_counted_as_exists(cal):
    # Fails if: legacy receipts (adjacent-day near-duplicate rejections) still count as "already in calendar", so the day is never written
    old = SimpleNamespace(status="failed", error="家庭日历这天前后已有同名 / 近似「x」的安排,⛔ 没有新建:")
    assert F._pick_rid(date(2026, 11, 25), lambda rid: old if rid.endswith("20261125") else None) \
        == "school-familyday-exs-20261125-r2"
    same = SimpleNamespace(status="failed", error=f"家庭日历{CW.SAME_DAY_ALL_DAY_MARK}「x」,⛔ 没有新建:")
    assert F._pick_rid(date(2026, 11, 25), lambda rid: same) == "school-familyday-exs-20261125"


def test_exists_receipt_expires_and_rechecks_calendar(cal):
    # Fails if: a "same-day same-name all-day exists" failure receipt is replayed forever, so after the manual event is
    # deleted / moved every source still reports "exists" and never recreates; or ids churn before the recheck expires
    _manual(cal, "manual-25", date(2026, 11, 25), date(2026, 11, 26))
    a = F.apply("Family Morning: Nov. 25th", TODAY, execute=cal.execute, get=cal.store.get)
    t0 = datetime.fromisoformat(cal.store.get("school-familyday-exs-20261125").updated_at)
    soon = F.apply("Family Morning: Nov. 25th", TODAY, execute=cal.execute, get=cal.store.get, now=t0 + timedelta(hours=2))
    assert [r.status for r in a + soon] == ["exists", "exists"] and cal.store.get("school-familyday-exs-20261125-r2") is None
    later = F.apply("Family Morning: Nov. 25th", TODAY, execute=cal.execute, get=cal.store.get, now=t0 + timedelta(days=1))
    assert [r.status for r in later] == ["exists"] and cal.fake.puts == 0           # expired recheck: still there -> record exists again
    t1 = datetime.fromisoformat(cal.store.get("school-familyday-exs-20261125-r2").updated_at)
    del cal.fake.res[CW.collection_path() + "manual-25.ics"]                       # the manual event gets deleted
    again = F.apply("Family Morning: Nov. 25th", TODAY, execute=cal.execute, get=cal.store.get, now=t1 + timedelta(hours=2))
    assert [r.status for r in again] == ["exists"] and cal.fake.puts == 0          # not expired: replay, don't hit the check
    redo = F.apply("Family Morning: Nov. 25th", TODAY, execute=cal.execute, get=cal.store.get, now=t1 + timedelta(days=1))
    assert [r.status for r in redo] == ["succeeded"] and cal.fake.puts == 1
    assert cal.store.get("school-familyday-exs-20261125-r3").status == "succeeded"
    assert [d for _, d in family_events(cal.fake)] == [date(2026, 11, 25)]
    rep = F.apply("Family Morning: Nov. 25th", TODAY, execute=cal.execute, get=cal.store.get, now=t1 + timedelta(days=9))
    assert [r.status for r in rep] == ["replayed"] and cal.fake.puts == 1          # once written, always replay


def test_pick_rid_exists_does_not_eat_failure_budget():
    # Fails if: expired "exists" receipts consume real-failure retry slots / ids keep changing after MAX_ATTEMPTS real failures
    now = datetime(2026, 11, 20, tzinfo=timezone.utc)
    old = (now - timedelta(days=2)).isoformat()
    ex = SimpleNamespace(status="failed", error=f"家庭日历{CW.SAME_DAY_ALL_DAY_MARK}「x」", updated_at=old)
    bad = SimpleNamespace(status="failed", error="HTTP 500", updated_at=old)
    recs = {"school-familyday-exs-20261125": ex, "school-familyday-exs-20261125-r2": bad,
            "school-familyday-exs-20261125-r3": ex, "school-familyday-exs-20261125-r4": bad}
    assert F._pick_rid(date(2026, 11, 25), recs.get, now) == "school-familyday-exs-20261125-r5"
    recs["school-familyday-exs-20261125-r5"] = bad
    assert F._pick_rid(date(2026, 11, 25), recs.get, now) == "school-familyday-exs-20261125-r5"   # 3rd real failure: stop switching
    assert F._pick_rid(date(2026, 11, 25), lambda rid: ex, now) == F.request_id(date(2026, 11, 25), F.MAX_ATTEMPTS + F.MAX_RECHECKS)
    weird = SimpleNamespace(status="failed", error=ex.error, updated_at="")
    assert F._pick_rid(date(2026, 11, 25), lambda rid: weird, now) == "school-familyday-exs-20261125"   # unparsable timestamp: treat as just checked


def test_receipt_written_before_dup_scope_replays_not_rejected(cal):
    # Fails if: a receipt written before dup_scope existed is replayed with new params under the same request_id, the
    # executor rejects the params-hash mismatch, and every source reports "not written"
    old = {k: v for k, v in F.params_for(date(2026, 11, 25)).items() if k != "dup_scope"}
    assert cal.execute("calendar.create_event", old, "school-familyday-exs-20261125").status == "succeeded"
    a = F.apply("Family Morning: Nov. 25th", TODAY, execute=cal.execute, get=cal.store.get)
    assert [r.status for r in a] == ["replayed"] and cal.fake.puts == 1


def test_no_keyword_never_touches_executor():
    # Fails if: notices without a family day still call the executor (extra writes / CalDAV calls)
    def boom(*a):
        raise AssertionError("should not be called")
    assert F.apply("Hero Day: November 13th", TODAY, execute=boom) == []
    assert [r.status for r in F.apply("Family Morning: Nov. 25th", TODAY, real=False)] == ["dry-run"]


# ---------------------------------------------------------------- replay: klasso-watch end to end (acceptance)

def _klasso():
    here = ROOT / "services" / "klasso_watch"
    sys.path.insert(0, str(here))
    spec = importlib.util.spec_from_file_location("klasso_watch_fd", here / "watch.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_replay_k2_newsletter_writes_nov25_once_and_push_says_added(cal, tmp_path):
    # Acceptance: replaying the K2 November newsletter -> exactly one 2026-11-25 family-day event; the push says
    # "已加日历" (added), other dates remain "可加日历(未自动写入)" (can add, not auto-written); replaying again (new state = re-push) adds nothing.
    # Fails if: klasso-watch doesn't wire family days / the push only says "can add" / the family day stays in the
    # unwritten suggestions / a replay writes a second event
    W = _klasso()
    pushed = []

    def run(state):
        W.run(fetch=lambda known: {"feed": "", "notifications": "", "convs": convs, "conv_sigs": ["K2"]},
              summarize=lambda items, today, images=(), **kw: dict(K2_SUMMARY),
              push=lambda t, b, rid, images=(), **kw: pushed.append((t, b, rid)) or "succeeded",
              state_path=state, today=TODAY, sleep=lambda s: None,
              download=lambda urls, dest: ([], [("9094bee0-f62f-4eaf-986b-a0627a0c5664.pdf", K2_PDF.split("]\n", 1)[1])]),
              alert_push=lambda *a: "succeeded",
              family_cal=lambda raw, mt, td: F.lines(F.apply(raw, td, model_text=mt, execute=cal.execute, get=cal.store.get)))
    for state in (tmp_path / "a.json", tmp_path / "b.json"):
        convs = []
        run(state)                                                           # first run only builds the baseline
        convs = [{"sig": "K2", "id": "conv.01M219BGJY65BH2G2M87PT4HB4", "full": K2_MSG,
                  "images": ["https://assets.klasso.example/x/9094bee0-f62f-4eaf-986b-a0627a0c5664.pdf"]}]
        run(state)
    assert len(pushed) == 2
    body = pushed[0][1]
    assert "已加日历:2026-11-25 Mia 学校家庭日(EXS)(全天)" in body
    sugg = next(ln for ln in body.splitlines() if ln.startswith("可加日历:"))
    assert "Family Morning" not in sugg and "11-13 Hero Day" in sugg and sugg.endswith("(未自动写入)")
    assert family_events(cal.fake) == [(CW.href_for("gideon-school-familyday-exs-20261125"), date(2026, 11, 25))]
    assert cal.fake.puts == 1 and "已加日历:2026-11-25" in pushed[1][1]
