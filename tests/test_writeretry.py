# -*- coding: utf-8 -*-
"""Retry after a failure before writing: a calendar write hitting a timeout / handshake timeout / 5xx is redone whole (incl. the pre-write duplicate read) after 1/5/10/15/20 minutes, at most 5 times.

Each test notes "what change turns it red". Clock, checkpoints (in memory), notifications, fake iCloud / fake HA are all injected; no network.
"""
from __future__ import annotations

import base64
import dataclasses
import importlib.util
import json
import sys
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from gideon import config as C
from gideon.adapters import flowgraph as FG
from gideon.connectors import _remote as R
from gideon.connectors import calendar_write as W
from gideon.core import writeflow as WF
from gideon.core import writeretry as WR
from gideon.core.executor import BeforeEffectError, Executor, RetryableBeforeEffectError
from gideon.core.store import Store
from tests.test_calendar_write import COL, FakeCalDAV, write_caps_enabled
from tests.test_writeflow import Clock, make_reg, saver_factory

pytestmark = pytest.mark.usefixtures("fake_caldav_pw")

ROOT = Path(__file__).resolve().parents[1]
NODE = ROOT / "src" / "gideon" / "node"
VAN = ZoneInfo("America/Vancouver")
T0 = datetime(2026, 12, 21, 17, 42, tzinfo=VAN)
EV = {"title": "牙医复诊", "date": "2026-12-22", "start": "09:00", "duration_min": "60"}
ORIGIN = {"bot": "elsa", "message_id": "om_visit"}


class Flaky(FakeCalDAV):
    """Fake iCloud + fake HA path: fail the first reads / writes per script. script: {"report": [...], "put": [...]},
    element = None (normal) / "read_timeout" (ssh timeout rc=124) / "handshake" (script returns not_sent) / "503" (write rejected with 5xx) /
    "write_timeout" (write request times out waiting for the reply, rc=124: outcome unknown)."""

    def __init__(self, script: dict):
        super().__init__()
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = {"report": 0, "get": 0, "put": 0}

    def run(self, argv, input=None, timeout=60):
        p = json.loads(base64.b64decode(argv[-1].split()[-1]))
        op = p["op"]
        if op in self.calls:
            self.calls[op] += 1
        step = (self.script.get(op) or [None]).pop(0) if self.script.get(op) else None
        if step == "read_timeout" or step == "write_timeout":
            return 124, "", f"timed out after {timeout}s"
        if step == "handshake":
            return 0, json.dumps({"error": "Unsent: _ssl.c:983: The handshake operation timed out", "not_sent": True}) + "\n", ""
        if step == "503":
            return 0, json.dumps({"status": 503, "ok": False, "precondition_failed": False}) + "\n", ""
        return super().run(argv, input, timeout)

    def mine(self):
        return [h for h in self.res if "gideon-" in h]


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "America/Vancouver")

    class E:
        pass
    e = E()
    e.clock, e.notes, e.saver = Clock(), [], FG.memory_checkpointer()
    e.clock.t = T0
    e.reg = C.load(write_caps_enabled(tmp_path))

    def mk(fake, can_wait=True, host="server", allow_any_host=True):
        return Executor(e.reg, Store(tmp_path / "g.db"), run=fake.run, now=e.clock, lock_dir=tmp_path / "l", host=host,
                        checkpointer=saver_factory(e.saver), can_wait=can_wait, allow_any_host=allow_any_host,
                        notify=lambda cap, rec, outcome: e.notes.append((cap.id, rec.request_id, outcome)) or "ok")
    e.mk = mk
    return e


def create(ex, rid, params=None, origin=ORIGIN, cap="calendar.create_event"):
    return ex.execute(cap, dict(params or EV), principal_kind="cli", principal_id="alex", request_id=rid, origin=origin)


def tick_to(env, fake, minutes: float, step: float = 1.0):
    """Advance the clock step minutes at a time and run a tick (like server's per-minute cron), minutes in total; a new executor each time (like a new process)."""
    for _ in range(int(minutes / step)):
        env.clock.go(step)
        WF.tick(env.mk(fake))


# ---------------------------------------------------------------- end to end: fake iCloud / fake HA

def test_third_try_succeeds_one_event_and_tells_original_thread(env):
    # Red if: a failure before writing is failed outright / a retry creates duplicates / success is not told to the original topic / the notice lacks the read-back time
    fake = Flaky({"report": ["read_timeout", "read_timeout"]})        # the duplicate read times out twice in a row, succeeds the 3rd time
    out = create(env.mk(fake), "rq-visit")
    assert out.status == "unknown" and out.pending, out.as_dict()      # same external contract as a queued read-back: ⛔ don't resend
    assert "nothing was written" in out.message and "Queued for automatic retry" in out.message and "don't resend" in out.message
    rec = env.mk(fake).store.get("rq-visit")
    assert rec.status == "running" and rec.phase == "retry" and rec.retries == 1
    assert datetime.fromisoformat(rec.next_at) == T0 + timedelta(minutes=1)         # 1st retry = 1 minute after the failure
    assert env.saver.status("executor:rq-visit") == "interrupted"
    tick_to(env, fake, 1)                                              # +1 min: 2nd attempt, still timing out → 5 minutes later
    rec = env.mk(fake).store.get("rq-visit")
    assert rec.status == "running" and rec.retries == 2 and rec.phase == "retry"
    assert fake.puts == 0 and fake.mine() == []                        # nothing in the calendar while failing
    tick_to(env, fake, 5)                                              # +6 min: 3rd attempt succeeds
    rec = env.mk(fake).store.get("rq-visit")
    assert rec.status == "succeeded" and rec.phase == "done" and rec.retries == 2
    assert fake.puts == 1 and len(fake.mine()) == 1                    # exactly one event in the calendar
    assert fake.calls["report"] == 3
    assert env.notes == [("calendar.create_event", "rq-visit", "succeeded")]
    title, body = WF.compose(env.reg.capability("calendar.create_event"), rec, "succeeded")
    assert "第 2 次重试写上" in body and "2026-12-22 09:00" in body and "America/Vancouver" in body       # the read-back time is carried as is
    tick_to(env, fake, 10)
    assert fake.puts == 1 and len(env.notes) == 1                      # once closed, tick leaves it alone


def test_five_failures_then_failed_with_nothing_half_written(env):
    # Red if: retry count / gaps are not 1/5/10/15/20 min × 5 / Alex is not told after failing / the calendar is left half written
    fake = Flaky({"report": ["read_timeout"] * 9})
    create(env.mk(fake), "rq-dead")
    times = []
    orig = fake.run

    def spy(argv, input=None, timeout=60):
        if json.loads(base64.b64decode(argv[-1].split()[-1]))["op"] == "report":
            times.append(env.clock.t)
        return orig(argv, input, timeout)
    fake.run = spy
    tick_to(env, fake, 60)
    rec = env.mk(fake).store.get("rq-dead")
    assert rec.status == "failed" and rec.retries == 5 and rec.result is None
    assert [round((t - T0).total_seconds() / 60) for t in times] == [1, 6, 16, 31, 51]      # first at T0; retries at +1 / +6 / +16 / +31 / +51
    assert fake.calls["report"] == 6 and fake.puts == 0 and fake.mine() == []
    assert env.notes == [("calendar.create_event", "rq-dead", "failed")]
    title, body = WF.compose(env.reg.capability("calendar.create_event"), rec, "failed")
    assert "一直没写上" in title and "1/5/10/15/20" in body and "没有写入任何东西" in body and "timed out" in body
    assert "读回核到没生效" not in body
    assert env.saver.status("executor:rq-dead") == "done"


def test_handshake_timeout_on_put_retries_and_creates_exactly_one(env):
    # Red if: an iCloud TLS handshake timeout is recorded unknown as "outcome unclear" / the retry creates two
    fake = Flaky({"put": ["handshake"]})
    out = create(env.mk(fake), "rq-hs")
    assert out.status == "unknown" and out.pending and "Queued" in out.message and fake.mine() == []
    tick_to(env, fake, 1)
    rec = env.mk(fake).store.get("rq-hs")
    assert rec.status == "succeeded" and fake.puts == 1 and len(fake.mine()) == 1


def test_5xx_rejection_on_create_retries(env):
    # Red if: iCloud 5xx (not accepted) is treated as a permanent refusal and failed outright
    fake = Flaky({"put": ["503"]})
    assert create(env.mk(fake), "rq-503").pending
    tick_to(env, fake, 1)
    assert env.mk(fake).store.get("rq-503").status == "succeeded" and len(fake.mine()) == 1


def test_five_5xx_in_a_row_on_create_ends_unknown_not_failed(env):
    # 5xx does not mean not accepted (a gateway may answer 502 / 504 after upstream committed). Red if: 5 straight 5xx report that nothing was written
    fake = Flaky({"put": ["503"] * 9})
    create(env.mk(fake), "rq-5xx")
    tick_to(env, fake, 60)
    rec = env.mk(fake).store.get("rq-5xx")
    assert rec.status == "unknown" and rec.retries == 5 and "unsure whether it was accepted" in rec.error
    assert env.notes == [("calendar.create_event", "rq-5xx", "unknown")]
    body = WF.compose(env.reg.capability("calendar.create_event"), rec, "unknown")[1]
    assert "别重发" in body and "没有写入任何东西" not in body


def test_hand_over_that_lost_the_race_does_not_wipe_a_written_result(env, monkeypatch):
    # The hand-over is slower than the first backoff: the retry already wrote and reached read-back, then the PG checkpoint fails → was recorded failed, result wiped, "not written".
    # Red if: run_write closes using the rhandover verdict from before the hand-over
    fake = Flaky({"report": ["read_timeout"]})

    def slow_hand_over(ex, flow, cap, rid):
        ex.store.save_result(rid, {"href": "h", "uid": "u"})            # redone and written during the hand-over
        ex.store.set_flow(rid, phase="readback")
        return "cannot connect to the checkpoint DB(OperationalError)"
    monkeypatch.setattr(WF, "_hand_over", slow_hand_over)
    out = create(env.mk(fake), "rq-race")
    rec = env.mk(fake).store.get("rq-race")
    assert out.status == "unknown" and "nothing was written" not in out.message.lower() and "can't recheck automatically" in out.message
    assert rec.status == "unknown" and rec.result == {"href": "h", "uid": "u"}


def test_hand_over_lock_conflict_keeps_retry_phase_not_wait(env, monkeypatch):
    # A thread lock conflict turned rhandover into the read-back wait; tick read back a receipt with no result and the retry never happened.
    # Red if: the conflict branch always writes wait
    fake = Flaky({"report": ["read_timeout"]})

    def busy(*a, **kw):
        raise FG.FlowError("executor:rq-busy is running elsewhere")
    monkeypatch.setattr(FG, "run_thread", busy)
    out = create(env.mk(fake), "rq-busy")
    assert out.status == "unknown" and out.pending and env.mk(fake).store.get("rq-busy").phase == "retry"


def test_effect_reentry_after_written_goes_to_readback_not_unknown(env):
    # The redo wrote and the receipt reached read-back, but the process died before committing the effect checkpoint → re-entering effect closed unknown, skipping read-back.
    # Red if: re-entry only knows prepare / retry; dying inside the handler (phase=effect) must still be unknown
    fake = Flaky({"report": ["read_timeout"]})
    create(env.mk(fake), "rq-re")
    ex = env.mk(fake)
    flow = WF.flow_for(ex, ex.store.get("rq-re"))
    ex.store.save_result("rq-re", {"href": "h"})
    ex.store.set_flow("rq-re", phase="readback")
    assert flow.effect({})["verdict"] == "returned"
    ex.store.set_flow("rq-re", phase="effect")
    out = flow.effect({})
    assert out["verdict"] == "effect_error" and out["outcome"] == "unknown"


def test_queued_retry_rechecks_principal_and_params(env, monkeypatch):
    # A due redo still writes with a revoked identity and old params. Red if: the tick redo only checks capability status / runs_on
    fake = Flaky({"report": ["read_timeout"] * 3})
    create(env.mk(fake), "rq-id")
    ex = env.mk(fake)
    ex.store.db.execute("update receipts set principal='cli:nobody-here' where request_id='rq-id'")
    n = fake.calls["report"]
    env.clock.go(2)
    WF.tick(env.mk(fake))
    rec = env.mk(fake).store.get("rq-id")
    assert rec.status == "failed" and "requester's identity" in rec.error and fake.calls["report"] == n
    create(env.mk(fake), "rq-pa")
    n = fake.calls["report"]
    from types import SimpleNamespace
    import gideon.core.params as P
    monkeypatch.setattr(P, "normalize", lambda cap, raw, **kw: (None, SimpleNamespace(missing=["title"], invalid={})))
    env.clock.go(2)
    WF.tick(env.mk(fake))
    rec = env.mk(fake).store.get("rq-pa")
    assert rec.status == "failed" and "params" in rec.error and fake.calls["report"] == n


def test_calendar_events_keeps_retryable_kind_for_callers(monkeypatch):
    # calendar.events rebuilds the exception with type(e)(diag) to add a diagnosis; RetryableBeforeEffectError needs kind and would degrade to RuntimeError,
    # so write capabilities reading the school calendar through it lose retry eligibility. Red if: kind is dropped on rebuild
    from gideon.connectors import calendar as CAL
    monkeypatch.setattr(CAL.CF, "judge", lambda **kw: {"label": "fallback", "verdict": "try later"})

    class Ctx:
        now = staticmethod(lambda: T0)
        registry = None
        run = staticmethod(lambda argv, input=None, timeout=60: (124, "", "timed out after 60s"))
    with pytest.raises(RetryableBeforeEffectError) as e:
        CAL.events({"start": T0.date(), "days": 1}, Ctx())
    assert e.value.kind == "read_timeout" and "fallback" in str(e.value)


def test_write_timeout_is_unknown_and_never_retried(env):
    # Violation sample. Red if: a write that timed out waiting for the reply (may have reached iCloud) is blindly rewritten as a pre-write failure → may create two
    fake = Flaky({"put": ["write_timeout"]})
    out = create(env.mk(fake), "rq-wt")
    assert out.status == "unknown" and not out.pending and "don't rerun" in out.message
    tick_to(env, fake, 30)
    assert fake.calls["put"] == 1 and env.notes == []
    assert env.mk(fake).store.get("rq-wt").status == "unknown"


def test_duplicate_refusal_is_not_retried(env):
    # Violation sample. Red if: a definite refusal (duplicate check found the same event) is queued for retry too
    fake = Flaky({})
    assert create(env.mk(fake), "rq-a").status == "succeeded"
    out = create(env.mk(fake), "rq-b")
    assert out.status == "failed" and not out.pending and fake.puts == 1
    tick_to(env, fake, 30)
    assert fake.puts == 1 and env.notes == []


def test_no_tick_host_fails_honestly_without_leftover(env):
    # Red if: this machine has no read-back tick yet pretends it will retry (receipt stays running forever)
    fake = Flaky({"report": ["read_timeout"]})
    out = create(env.mk(fake, can_wait=False), "rq-nt")
    assert out.status == "failed" and not out.pending and "can't retry automatically" in out.message
    rec = env.mk(fake).store.get("rq-nt")
    assert rec.status == "failed" and rec.phase == "done" and fake.mine() == []


def test_replay_while_queued_does_not_rerun(env):
    # Red if: the same request_id arriving while queued reruns the handler / answers "executed" so the caller resends
    fake = Flaky({"report": ["read_timeout"] * 3})
    create(env.mk(fake), "rq-rp")
    n = fake.calls["report"]
    again = create(env.mk(fake), "rq-rp")
    assert again.pending and "not rerun" in again.message and "Queued" in again.message and fake.calls["report"] == n


def test_crash_after_requeued_effect_is_unknown_not_rerun(env, tmp_path):
    # Red if: the process dies inside the handler of a retry and the handler is rerun next time (it may have written)
    fake = Flaky({"report": ["read_timeout"]})
    create(env.mk(fake), "rq-cr")
    ex = env.mk(fake)
    ex.store.set_flow("rq-cr", phase="effect")                          # simulate: the process died halfway through the retried handler
    env.clock.go(40)
    out = ex.recover(older_than=timedelta(seconds=-5))
    assert out == 1 and ex.store.get("rq-cr").status == "unknown" and fake.puts == 0


def test_stale_requeue_thread_never_rewrites_after_pg_outage(env):
    # During a PG outage tick redid it without a checkpoint and wrote (the receipt left retry); after PG returns the old thread is resumed,
    # requeue_wait re-entry turns the receipt back into retry → written again. Red if: re-entry ignores the receipt phase
    fake = Flaky({"report": ["read_timeout"]})
    create(env.mk(fake), "rq-stale")
    ex = env.mk(fake)
    ex.store.set_flow("rq-stale", phase="wait", next_at=T0.isoformat(), retries=1, attempts=1)     # the checkpoint-less tick wrote, the read-back errored, moved to wait
    n = fake.calls["report"]
    env.clock.go(2)
    out = WF.tick(env.mk(fake))
    rec = env.mk(fake).store.get("rq-stale")
    assert fake.calls["report"] == n and fake.puts == 0, out        # the old thread resumed but did nothing more
    assert rec.phase != "retry" and rec.status == "running"


def test_handover_slower_than_first_backoff_still_retries(env):
    # The PG hand-over outlasts the first backoff, rhandover goes straight to effect when due; it only knew prepare / retry → recorded unknown, never retried
    fake = Flaky({"report": ["read_timeout"]})
    create(env.mk(fake), "rq-slow")
    ex = env.mk(fake)
    ex.store.set_flow("rq-slow", phase="rhandover", next_at=T0.isoformat())
    flow = WF.flow_for(ex, ex.store.get("rq-slow"))
    flow.build().invoke({"request_id": "rq-slow", "capability": "calendar.create_event", "mode": "tick", "durable": True})
    rec = ex.store.get("rq-slow")
    assert rec.status == "succeeded" and len(fake.mine()) == 1


def test_queued_retry_rechecks_capability_is_still_runnable(env):
    # The capability is disabled / not in this machine's runs_on after queuing, yet written when due. Red if: the tick redo ignores runs_on / enabled state
    fake = Flaky({"report": ["read_timeout"] * 3})
    create(env.mk(fake), "rq-run")
    n = fake.calls["report"]
    env.clock.go(2)
    WF.tick(env.mk(fake, host="rusty", allow_any_host=False))        # create_event runs on server / mac only
    rec = env.mk(fake).store.get("rq-run")
    assert rec.status == "failed" and "runs_on" in rec.error and "nothing written" in rec.error
    assert fake.calls["report"] == n and fake.puts == 0
    assert env.notes == [("calendar.create_event", "rq-run", "failed")]


def test_second_put_of_split_after_first_put_is_unknown_not_requeued(env):
    # The first PUT of a series split (UNTIL on the old series) took effect; a handshake timeout on the second must not queue a full redo as "not written".
    # Red if: _put_new_series lets RetryableBeforeEffectError through
    fake = Flaky({"put": [None, "handshake"]})
    out = env.mk(fake).execute("calendar.update_event", {"uid": "piano-1", "scope": "following", "occurrence": "2026-10-24T17:15:00-07:00",
                                                       "location": "新教室"}, principal_kind="cli", principal_id="alex", request_id="u-split")
    assert out.status == "unknown" and not out.pending and "旧系列已经加了 UNTIL" in out.message
    tick_to(env, fake, 30)
    assert fake.calls["put"] == 2 and env.notes == []


def test_update_event_5xx_is_not_requeued(env):
    # Red if: update_event blindly redoes on 5xx (following writes in two steps, the first may have committed)
    fake = Flaky({"put": ["503"]})
    out = env.mk(fake).execute("calendar.update_event", {"uid": "piano-1", "scope": "series", "location": "新教室"},
                               principal_kind="cli", principal_id="alex", request_id="u-5xx")
    assert out.status == "failed" and not out.pending and fake.calls["put"] == 1


def test_create_recurring_success_notice_carries_readback_time(env):
    # verify_create_recurring did not return dtstart, so the success notice of a retried recurring event lacked the read-back time
    fake = Flaky({"report": ["read_timeout"]})
    params = {"title": "游泳课", "date": "2026-12-26", "start": "10:00", "duration_min": "45", "rrule": "FREQ=WEEKLY;BYDAY=SA"}
    out = env.mk(fake).execute("calendar.create_recurring", params, principal_kind="cli", principal_id="alex", request_id="rr-1", origin=ORIGIN)
    assert out.status == "unknown" and out.pending, out.as_dict()        # duplicate check (report) times out → queued
    tick_to(env, fake, 1)
    rec = env.mk(fake).store.get("rr-1")
    assert rec.status == "succeeded" and rec.retries == 1, rec.error
    assert "dtstart" in rec.verify and "2026-12-26 10:00" in WF.compose(env.reg.capability("calendar.create_recurring"), rec, "succeeded")[1]


# ---------------------------------------------------------------- registry table

def test_every_calendar_write_capability_is_registered_in_table():
    # Red if: a new calendar write capability does not register whether to retry pre-write failures (required of every calendar write)
    reg = C.load(ROOT / "config")
    assert WR.uncovered(reg.capabilities) == []
    covered = {c.id for c in reg.capabilities if c.kind == "write" and c.id in WR.TABLE}
    assert covered == set(WR.TABLE)                                     # no ghost entries in the table (capability renamed / removed)


def test_unregistered_calendar_write_is_caught_violation_sample():
    # Violation sample: pretend a new calendar write capability is missing from the table → uncovered names it
    reg = C.load(ROOT / "config")
    base = next(c for c in reg.capabilities if c.id == "calendar.create_event")
    fake_cap = dataclasses.replace(base, id="calendar.brand_new_write")
    assert WR.uncovered([*reg.capabilities, fake_cap]) == ["calendar.brand_new_write"]
    assert not WR.allowed("calendar.brand_new_write", "read_timeout")


def test_gaps_match_writeflow_and_idempotence_split():
    # Red if: retry gaps and read-back backoff differ in rhythm; delete / cancel / single-occurrence edits blindly redo on 5xx too
    assert [WF.gap_minutes(n) for n in range(1, 6)] == list(WR.GAPS_MIN) == [1, 5, 10, 15, 20]
    assert WR.allowed("calendar.create_event", "write_5xx") and WR.allowed("calendar.create_recurring", "write_5xx")
    for cid in ("calendar.delete_event", "calendar.delete_series", "calendar.cancel_occurrence", "calendar.move_occurrence",
                "calendar.update_event", "calendar.school_follow", "calendar.update_series",
                "calendar.school_day_sync", "calendar.school_day_pause"):
        assert WR.allowed(cid, "read_timeout") and WR.allowed(cid, "handshake") and not WR.allowed(cid, "write_5xx")
    assert not WR.allowed("calendar.create_event", "") and not WR.allowed("calendar.create_event", "duplicate")


def test_classify_read_error():
    # Red if: unrecognized errors are retried as temporary (definite refusals retried forever); recognizable timeouts / 5xx are missed
    c = WR.classify_read_error
    assert c("ha_api.py:TimeoutError: timed out") == "read_timeout"
    assert c("running ha_api.py on hassio@192.0.2.10 failed (rc=124): timed out after 60s") == "read_timeout"
    assert c("caldav.py:URLError: <urlopen error _ssl.c:983: The handshake operation timed out>") == "handshake"
    assert c("caldav.py:REPORT returned 503") == "read_5xx" and c("ha_api.py:HTTPError: HTTP Error 502: Bad Gateway") == "read_5xx"
    assert c("ssh: connect to host x port 22: Connection refused") == "connect"
    assert c("no such capability") is None and c("the event was just changed by someone else (ETag mismatch), nothing written") is None and c("") is None


# ---------------------------------------------------------------- write graph in general (fake handler): unregistered kinds are not queued

def _flow_reg(tmp_path, cap_id):
    caps = f"""
[[capability]]
id = "{cap_id}"
expert = "gideon-dev"
title = "test write {cap_id} (description)"
kind = "write"
status = "enabled"
runs_on = ["mac"]
handler = "tests.test_writeretry:h_flaky"
verify = "tests.test_writeretry:v_ok"
verified = "test"
[capability.params.name]
type = "str"
required = true
"""
    return make_reg(tmp_path, caps)


SEQ: list = []


def h_flaky(params, ctx):
    SEQ.append(ctx.request_id)
    kind = params["name"]
    if kind == "ok":
        return {"done": True}
    if kind == "plain":
        raise BeforeEffectError("the event was just changed by someone else (ETag mismatch)")
    raise RetryableBeforeEffectError("iCloud answered 503", kind)


def v_ok(params, result, ctx):
    return True, {"readback": "ok"}


@pytest.mark.parametrize("cap_id,kind", [("calendar.delete_event", "write_5xx"),     # the capability is in the table, but this failure kind is not registered
                                         ("w.notable", "read_timeout"),                # the capability is not in the table at all
                                         ("calendar.create_event", "weird")])          # unknown kind
def test_unregistered_retryable_failure_is_plain_failed(tmp_path, cap_id, kind):
    # Violation sample. Red if: a handler saying "retryable" is enough to queue (bypassing the table)
    SEQ.clear()
    reg = _flow_reg(tmp_path, cap_id)
    clock = Clock()
    ex = Executor(reg, Store(tmp_path / "g.db"), now=clock, lock_dir=tmp_path / "l", host="mac", can_wait=True,
                  checkpointer=saver_factory(FG.memory_checkpointer()))
    out = ex.execute(cap_id, {"name": kind}, principal_kind="cli", principal_id="alex", request_id="r-x")
    assert out.status == "failed" and not out.pending and "503" in out.message
    WF.tick(ex)
    assert SEQ == ["r-x"] and ex.store.get("r-x").phase == "done"


# ---------------------------------------------------------------- lower layers: node scripts / remote calls / store / Elsa

class _Ctx:
    def __init__(self, run):
        self.run, self.registry = run, None


def _ssh(rc, out="", err=""):
    return lambda argv, input=None, timeout=60: (rc, out, err)


def test_remote_read_failures_are_retryable_but_write_failures_stay_unknown():
    # Red if: a calendar read timeout is still a plain BeforeEffectError (never retried); or a write timeout is upgraded to retryable (blind rewrite)
    with pytest.raises(RetryableBeforeEffectError) as e:
        R.run_node_script(_Ctx(_ssh(124, "", "timed out after 60s")), "h", "ha_api.py", {"op": "calendar"}, timeout=60)
    assert e.value.kind == "read_timeout"
    with pytest.raises(RetryableBeforeEffectError) as e:
        R.run_node_script(_Ctx(_ssh(0, json.dumps({"error": "TimeoutError: timed out"}))), "h", "ha_api.py", {})
    assert e.value.kind == "read_timeout"
    with pytest.raises(R.RemoteOutcomeUnknown):
        R.run_node_script(_Ctx(_ssh(124, "", "timed out after 60s")), "h", "caldav.py", {"op": "put"}, side_effect=True)
    with pytest.raises(R.RemoteOutcomeUnknown):
        R.run_node_script(_Ctx(_ssh(0, json.dumps({"error": "TimeoutError: timed out"}))), "h", "caldav.py", {}, side_effect=True)
    with pytest.raises(R.RemoteOutcomeUnknown):      # dropped after connecting: the request may have arrived
        R.run_node_script(_Ctx(_ssh(255, "", "Connection reset by peer")), "h", "caldav.py", {}, side_effect=True)
    with pytest.raises(RetryableBeforeEffectError) as e:       # surely never connected
        R.run_node_script(_Ctx(_ssh(255, "", "ssh: connect to host h port 22: Connection refused")), "h", "caldav.py", {}, side_effect=True)
    assert e.value.kind == "connect"
    with pytest.raises(RetryableBeforeEffectError) as e:       # the script confirms nothing was sent (handshake timeout)
        R.run_node_script(_Ctx(_ssh(0, json.dumps({"error": "Unsent: handshake", "not_sent": True}))), "h", "caldav.py", {}, side_effect=True)
    assert e.value.kind == "handshake"
    with pytest.raises(BeforeEffectError) as e:                # the remote script crashed (rc=1): not temporary
        R.run_node_script(_Ctx(_ssh(1, "", "Traceback ... SyntaxError")), "h", "ha_api.py", {})
    assert not isinstance(e.value, RetryableBeforeEffectError)


def _load(name):
    spec = importlib.util.spec_from_file_location(name + "_t", NODE / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_caldav_script_marks_only_never_sent_failures(monkeypatch):
    # Red if: a bare "timed out" (may have been sent) is marked not_sent too; handshake timeout / refused / unresolvable names go unmarked
    import socket
    m = _load("caldav")
    assert m.never_sent(urllib.error.URLError(socket.gaierror(-2, "Name or service not known")))
    assert m.never_sent(urllib.error.URLError(ConnectionRefusedError(111, "refused")))
    assert m.never_sent(TimeoutError("_ssl.c:983: The handshake operation timed out"))
    assert not m.never_sent(TimeoutError("timed out"))
    assert not m.never_sent(urllib.error.URLError(TimeoutError("timed out")))
    assert not m.never_sent(ConnectionResetError(104, "reset"))

    def boom(req, timeout=0):
        raise TimeoutError("_ssl.c:983: The handshake operation timed out")
    monkeypatch.setattr(m.urllib.request, "urlopen", boom)
    monkeypatch.setattr(m, "GIDEON_SECRETS", {"password": "x"})
    payload = {"op": "put", "calendar_url": W.FAMILY["calendar_url"], "username": "u", "href": W.href_for("gideon-x"),
               "ics": "x", "if_match": None}
    monkeypatch.setattr(sys, "argv", ["x", base64.b64encode(json.dumps(payload).encode()).decode()])
    try:
        m.main()
    except m.Unsent as e:
        assert "handshake" in str(e)
    else:
        raise AssertionError("a handshake timeout must raise Unsent")


class _Resp:
    def __init__(self, body="{}"):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self.body.encode()


def _ha(monkeypatch, tmp_path, steps):
    m = _load("ha_api")
    tok = tmp_path / "tok"
    tok.write_text("t")
    monkeypatch.setattr(m, "TOKEN_FILE", str(tok))
    calls = []

    def fake(req, timeout=0):
        calls.append(timeout)
        step = steps[len(calls) - 1]
        if isinstance(step, Exception):
            raise step
        return _Resp(step)
    monkeypatch.setattr(m.urllib.request, "urlopen", fake)
    return m, calls


def test_ha_api_retries_timeout_once_and_keeps_20s_cap(monkeypatch, tmp_path):
    # Red if: reading the HA calendar does not retry on TimeoutError; a timeout is tried 3+ times (total exceeds the outer ssh 60s); the per-call cap is silently relaxed
    m, calls = _ha(monkeypatch, tmp_path, [TimeoutError("timed out"), '[{"summary":"x"}]'])
    assert m.get("/calendars/calendar.x?a=1") == [{"summary": "x"}] and calls == [20, 20]
    m, calls = _ha(monkeypatch, tmp_path, [urllib.error.URLError(TimeoutError("timed out")), TimeoutError("timed out"), "[]"])
    with pytest.raises(Exception) as e:
        m.get("/x")
    assert len(calls) == 2 and m._is_timeout(e.value)                  # a timeout gets 1 extra try: 2 in total ≤ 40s + margin
    m, calls = _ha(monkeypatch, tmp_path, [urllib.error.URLError("Connection refused"), "[]"])
    with pytest.raises(urllib.error.URLError):
        m.get("/x")
    assert len(calls) == 1                                              # non-timeout network errors are not retried here


def test_ha_api_wall_clock_caps_each_attempt(monkeypatch, tmp_path):
    # urlopen(timeout=20) limits single blocking operations only; the total can far exceed 20s. Red if: no wall-clock limit on the whole request
    import time
    m, calls = _ha(monkeypatch, tmp_path, [])
    monkeypatch.setattr(m, "TIMEOUT_S", 0.05)

    def slow(req, timeout=0):
        calls.append(timeout)
        for _ in range(300):             # every block stays under the socket timeout yet never ends; without the wall clock it fails after 3s (⛔ never really hang)
            time.sleep(0.01)
        raise AssertionError("not interrupted by the wall clock")
    monkeypatch.setattr(m.urllib.request, "urlopen", slow)
    t0 = time.monotonic()
    with pytest.raises(TimeoutError):
        m.get("/x")
    assert len(calls) == 2 and time.monotonic() - t0 < 2


def test_ha_api_502_still_three_tries_and_budget_guard(monkeypatch, tmp_path):
    # Red if: the existing 502/503/504 retry breaks; no total budget (another try after two 20s timeouts + a slow 502 exceeds ssh's 60s)
    err = urllib.error.HTTPError("u", 502, "Bad Gateway", {}, None)
    m, calls = _ha(monkeypatch, tmp_path, [err, err, err])
    with pytest.raises(urllib.error.HTTPError):
        m.get("/x")
    assert len(calls) == 3
    t = iter([0, 40])                                                # 40s gone after the 1st: another 20s would exceed the 50s budget → no retry
    m, calls = _ha(monkeypatch, tmp_path, [TimeoutError("timed out"), "[]"])
    monkeypatch.setattr(m.time, "monotonic", lambda: next(t))
    with pytest.raises(TimeoutError):
        m.get("/x")
    assert len(calls) == 1


def test_store_recover_and_waiting_treat_retry_phases(tmp_path):
    # Red if: tick misses a due retry receipt (never retried); an rhandover that crashed mid hand-over is not given to tick; a machine without tick leaves it running forever
    st = Store(tmp_path / "g.db")
    for rid in ("a", "b", "c"):
        st.begin(request_id=rid, capability="calendar.create_event", kind="write", params={}, params_hash=rid, actor="x", principal="p")
    st.set_flow("a", phase="retry", next_at="2026-12-22T01:00:00+00:00", retries=1)
    st.set_flow("b", phase="retry", next_at="2026-12-22T09:00:00+00:00", retries=1)
    st.set_flow("c", phase="rhandover", next_at="2026-12-22T01:00:00+00:00", retries=1)
    assert [r.request_id for r in st.waiting(now_iso="2026-12-22T02:00:00+00:00", stuck_before_iso="2026-12-22T00:00:00+00:00")] == ["a"]
    from datetime import timezone
    now = datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)
    assert st.recover_stale("2999-01-01T00:00:00", now=now, tick=True) == 1        # only the one that crashed mid hand-over counts as changed
    assert st.get("c").phase == "retry" and st.get("a").status == "running" and st.get("b").status == "running"
    assert st.recover_stale("2999-01-01T00:00:00", now=now, tick=False) == 3
    assert {st.get(x).status for x in "abc"} == {"failed"} and st.get("a").phase == "done"


def test_elsa_calendar_read_failure_hint_is_code_decided():
    # Red if: after a calendar read timeout the model just answers "I'll create it later"; non-temporary errors / non-calendar reads get the hint too
    from gideon.gateway import agent as A
    reg = C.load(ROOT / "config")
    h = A.calendar_read_hint(reg, "calendar.events", {"status": "failed", "message": "execution failed: ha_api.py:TimeoutError: timed out"})
    assert "直接调对应的写能力" in h and "1/5/10/15/20" in h and "只回「等会儿再建" in h and "以写能力这次返回的结果为准" in h
    assert A.calendar_read_hint(reg, "calendar.events", {"status": "failed", "message": "bad calendar entity_id format"}) == ""
    assert A.calendar_read_hint(reg, "calendar.events", {"status": "succeeded", "message": ""}) == ""
    assert A.calendar_read_hint(reg, "ha.entity_state", {"status": "failed", "message": "TimeoutError"}) == ""
    assert A.calendar_read_hint(reg, "calendar.create_event", {"status": "failed", "message": "TimeoutError"}) == ""


def test_5xx_on_a_non_queued_write_is_unknown_not_failed():
    # Red if: a write from the public confirm card hitting iCloud 5xx (may have committed) is recorded failed, so the card can be clicked again = written twice
    from types import SimpleNamespace

    from gideon.core import writeflow as WF
    node = SimpleNamespace(cap=SimpleNamespace(id="calendar.create_event"), rid="mcp-confirm:mc-x:do:1")
    err = RetryableBeforeEffectError("HTTP 503", "write_5xx")
    cls = next(v for v in vars(WF).values() if isinstance(v, type) and "_requeue_or_fail" in vars(v))
    got = cls._requeue_or_fail(node, SimpleNamespace(retries=0), err)
    assert got["outcome"] == "unknown" and got["verdict"] == "effect_error"
