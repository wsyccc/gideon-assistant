# -*- coding: utf-8 -*-
"""Regression locks for issues found by an independent review; one test per finding."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from gideon.connectors import ics as I
from gideon.dev import quota as Q
from gideon.dev import relay as R
from tests.test_relay import SID, Clock, fake_claude, make_relay, rec_end, rec_user, write_session

VAN = ZoneInfo("America/Vancouver")


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path / "state"))


def test_1_active_session_not_nudged_at_normal_threshold(tmp_path, state):
    # Red when: a long tool still running (last entry tool_use) gets a concurrent resume after 20 minutes
    cfg = tmp_path / "cfg"
    tool = {"type": "assistant", "uuid": "t1", "timestamp": "2026-10-17T07:00:00Z",
            "message": {"stop_reason": "tool_use", "content": []}}
    p = write_session(cfg, [rec_user(), tool])
    now = datetime(2026, 10, 17, 8, 0, tzinfo=timezone.utc)
    os.utime(p, (now.timestamp() - 30 * 60,) * 2)
    exe = fake_claude(tmp_path, cfg, json.dumps([[rec_end(uuid="x")]]))
    r = make_relay(tmp_path, cfg, exe, Clock(now), nudge_idle_min=20)
    r.step()
    assert not (tmp_path / "calls").exists()
    os.utime(p, (now.timestamp() - 61 * 60,) * 2)               # only silence over 1 hour counts as stuck
    r.step()
    assert (tmp_path / "calls").exists()


def test_2_prompt_too_long_blocks_instead_of_retrying(tmp_path, state):
    cfg = tmp_path / "cfg"
    err = {"type": "assistant", "uuid": "e", "isApiErrorMessage": True, "apiErrorStatus": 400,
           "message": {"content": [{"type": "text", "text": "Prompt is too long"}]}}
    write_session(cfg, [rec_user(), err])
    r = make_relay(tmp_path, cfg, "/nonexistent", Clock(datetime(2026, 10, 17, tzinfo=timezone.utc)))
    assert r.step() == "blocked: fatal api error"


def test_3_clock_only_banner_long_past_means_tomorrow():
    now = datetime(2026, 10, 17, 23, 0, tzinfo=VAN)
    got = Q.parse_banner_reset("You've hit your session limit · resets 1am (America/Vancouver)", now=now)
    assert got == datetime(2026, 10, 18, 1, 0, tzinfo=VAN)
    just_past = Q.parse_banner_reset("You've hit your session limit · resets 10:30pm (America/Vancouver)", now=now)
    assert just_past == datetime(2026, 10, 17, 22, 30, tzinfo=VAN)        # just passed -> still today (resume immediately)


def test_4_stale_pid_is_not_alive_and_pid_removed(tmp_path, state):
    sdir = R.session_dir(SID)
    sdir.mkdir(parents=True)
    (sdir / "relay.pid").write_text(str(os.getpid()))          # a live pid that isn't the relay
    (sdir / "relay.lock").write_text("")
    assert R.status(SID)["relay_alive"] is False
    assert R.stop(SID) == "relay is not running"


def test_5_prompt_file_with_braces(tmp_path, state):
    r = make_relay(tmp_path, tmp_path, "x", Clock(datetime.now(timezone.utc)))
    r.prompt = 'example {"a": 1} when done {done_cmd}'
    assert '{"a": 1}' in r.continue_prompt() and "relay done" in r.continue_prompt()


def test_7_naive_datetime_is_home_tz_even_if_machine_is_utc(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    from gideon import config as C
    from gideon.core.params import normalize
    from gideon.timeutil import home_tz
    cap = C.Capability(id="x", expert="gideon", title="", kind="read", status="enabled",
                       params=(C.Param(name="t", type="datetime"),))
    p, _ = normalize(cap, {"t": "2026-11-05T16:00:00"}, today=datetime(2026, 11, 1).date(), tz=home_tz())
    # uses the family time zone (per tzdata; BC moved to permanent daylight time), not the machine's UTC
    assert p["t"].utcoffset() == datetime(2026, 11, 5, 16, tzinfo=VAN).utcoffset() != timedelta(0)


def test_8_prepare_errors_are_failed_not_unknown(tmp_path, monkeypatch):
    from tests.test_calendar_write import FakeCalDAV, go, write_caps_enabled
    from gideon import config as C
    from gideon.core.executor import Executor
    from gideon.core.store import Store
    monkeypatch.setenv("TZ", "America/Vancouver")
    fake = FakeCalDAV()
    single = "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:one\r\nDTSTART:20261024T001500Z\r\nSUMMARY:x\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    fake.res = {next(iter(fake.res)).rsplit("/", 1)[0] + "/one.ics": ("e9", single)}
    ex = Executor(C.load(write_caps_enabled(tmp_path)), Store(tmp_path / "g.db"), run=fake.run, lock_dir=tmp_path / "l")
    out = go(ex, "calendar.cancel_occurrence", {"uid": "one", "occurrence": "2026-10-23T17:15:00-07:00"}, "rq")
    assert out.status == "failed" and fake.puts == 0                    # not a duplicate event: nothing written -> failed


def test_10_put_transport_failure_is_unknown(fake_caldav_pw):
    from gideon.connectors import calendar_write as W
    from gideon.connectors._remote import RemoteOutcomeUnknown

    class Ctx:
        run = staticmethod(lambda *a, **k: (124, "", "timed out after 60s"))
    with pytest.raises(RemoteOutcomeUnknown):
        W.caldav(Ctx, "put", href=W.href_for("u"), ics="x", if_match=None)
    from gideon.core.executor import BeforeEffectError
    with pytest.raises(BeforeEffectError):                              # read-only request timed out: no side effects
        W.caldav(Ctx, "get", href=W.href_for("u"))


def test_12_unescape_literal_backslash_n():
    s = "path C:\\new"
    assert I.unescape_text(I.escape_text(s)) == s


def test_13_same_meaning_same_request_id(tmp_path):
    from tests.test_gateway import make
    from gideon.gateway.agent import request_id_for
    ex, _ = make(tmp_path)
    a = request_id_for("m", "t.write", {"name": "piano"}, ex.normalized_hash("t.write", {"name": "piano"}))
    b = request_id_for("m", "t.write", {"name": "piano"}, ex.normalized_hash("t.write", {"name": "piano"}))
    assert a == b
    assert ex.normalized_hash("t.read", {"n": "2"}) == ex.normalized_hash("t.read", {"n": 2})


def test_14_watermark_uses_stat_taken_before_hashing(tmp_path):
    from gideon.sessions import archive as A
    from tests.test_sessions import claude_session, local_runner
    home, nas = tmp_path / "h", tmp_path / "n"
    home.mkdir(), nas.mkdir()
    p = claude_session(home, ".claude_all", f"{home}/Personal/G", "s1")
    run = local_runner(nas)

    def run_and_append(cmd, data):                                       # after validation, before recording the watermark, the session wrote another line
        out = run(cmd, data)
        with p.open("a") as fh:
            fh.write('{"late":1}\n')
        return out
    idx = A.Index(home / "i.json")
    A.sync(home, idx, run_and_append, host="mac")
    assert not idx.up_to_date(p)                                         # the new tail must not count as archived
