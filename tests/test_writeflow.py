# -*- coding: utf-8 -*-
"""The executor's generic write graph (bl-16b9dde6, src/gideon/core/writeflow.py): prepare → effect (once) → three-way readback → backoff re-read → verdict told to Alex.
Each case says what change makes it red. Clock, checkpointer (in memory, instead of the NAS PG) and notifications are injected."""
from __future__ import annotations

import shutil
import textwrap
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gideon import config as C
from gideon.adapters import flowgraph as FG
from gideon.core import writeflow as WF
from gideon.core.executor import NOT_EFFECTIVE, BeforeEffectError, Executor, ReadbackError
from gideon.core.store import Store
from gideon.timeutil import home_tz

ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc)

CALLS: list = []          # one entry per handler call (locks "effect runs only once")
VERIFY: list = []         # one entry per verify call
FLAKY = {"fail": 0}       # how many more flaky readbacks must fail


def h_write(params, ctx):
    CALLS.append(ctx.request_id)
    return {"message_id": f"<{ctx.request_id}@x>", "to": params["name"]}


def h_before(params, ctx):
    CALLS.append(ctx.request_id)
    raise BeforeEffectError("cannot connect")


def h_after(params, ctx):
    CALLS.append(ctx.request_id)
    raise RuntimeError("dropped after handing over the mail")


def v_ok(params, result, ctx):
    VERIFY.append(ctx.request_id)
    return True, {"sent_uid": 1506}


def v_flaky(params, result, ctx):
    """The first FLAKY['fail'] calls fail fetching the secret (psql rc=-2), later ones read."""
    VERIFY.append(ctx.request_id)
    if FLAKY["fail"] > 0:
        FLAKY["fail"] -= 1
        raise RuntimeError("reading gmail.app_password failed: psql rc=-2")
    return True, {"sent_uid": 1506, "message_id": result["message_id"]}


def v_down(params, result, ctx):
    VERIFY.append(ctx.request_id)
    raise ReadbackError("IMAP unreachable")


def v_noeff(params, result, ctx):
    VERIFY.append(ctx.request_id)
    return NOT_EFFECTIVE, {"readback": "Sent 里明确没有"}


def v_false(params, result, ctx):
    VERIFY.append(ctx.request_id)
    return False, {"readback": "内容不符"}


def _cap(cid, handler, verify, extra=""):
    return f"""
[[capability]]
id = "{cid}"
expert = "gideon-dev"
title = "测试写 {cid}(说明)"
kind = "write"
status = "enabled"
runs_on = ["mac"]
handler = "tests.test_writeflow:{handler}"
verify = "tests.test_writeflow:{verify}"
verified = "test"
{extra}
[capability.params.name]
type = "str"
required = true
"""


CAPS = "".join([
    _cap("w.ok", "h_write", "v_ok"),
    _cap("w.flaky", "h_write", "v_flaky", 'done_phrase = "已发送"\ncheck_hint = "去 Gmail 已发送里找"'),
    _cap("w.down", "h_write", "v_down"),
    _cap("w.noeff", "h_write", "v_noeff"),
    _cap("w.false", "h_write", "v_false"),
    _cap("w.before", "h_before", "v_ok"),
    _cap("w.after", "h_after", "v_ok"),
    _cap("w.short", "h_write", "v_down", "readback_window_min = 0"),
    _cap("w.two", "h_write", "v_down", "readback_window_min = 2"),
])


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t

    def go(self, minutes: float):
        self.t += timedelta(minutes=minutes)


def make_reg(tmp_path: Path, caps: str = CAPS):
    d = tmp_path / "cfg"
    d.mkdir(exist_ok=True)
    for f in ("experts.toml", "machines.toml", "actors.toml"):
        shutil.copy(ROOT / "config" / f, d / f)
    (d / "capabilities.toml").write_text(textwrap.dedent(caps))
    return C.load(d)


def saver_factory(saver):
    @contextmanager
    def cp(flow):
        yield saver
    return cp


def broken_cp(flow):
    raise FG.FlowError("cannot connect to PG 10.0.1.10:5433")


@pytest.fixture
def env(tmp_path):
    CALLS.clear()
    VERIFY.clear()
    FLAKY["fail"] = 0
    reg = make_reg(tmp_path)
    clock, notes, saver = Clock(), [], FG.memory_checkpointer()

    def mk(*, checkpointer=None, can_wait=True):
        return Executor(reg, Store(tmp_path / "g.db"), now=clock, lock_dir=tmp_path / "locks", host="mac",
                        checkpointer=checkpointer or saver_factory(saver), can_wait=can_wait,
                        notify=lambda cap, rec, outcome: notes.append((cap.id, rec.request_id, outcome)) or "ok")

    class E:
        pass
    e = E()
    e.reg, e.clock, e.notes, e.saver, e.mk, e.ex, e.tmp = reg, clock, notes, saver, mk, mk(), tmp_path
    return e


def run(ex, cap, rid, name="jamie@example.com", origin=None):
    return ex.execute(cap, {"name": name}, principal_kind="cli", principal_id="alex", request_id=rid, origin=origin)


def tick_until(env, minutes: float, step: float = 1.0):
    """Run tick every `step` minutes for `minutes` minutes of clock time (mimics the server's cron)."""
    out = []
    for _ in range(int(minutes / step)):
        env.clock.go(step)
        out.append(WF.tick(env.mk()))
    return out


# ---------------------------------------------------------------- three-way readback

def test_readback_ok_is_succeeded_without_waiting(env):
    # Red if: a write capability is recorded successful without readback / success also queues later readbacks / handler called more than once
    out = run(env.ex, "w.ok", "r-ok")
    assert out.status == "succeeded" and out.receipt.verify == {"sent_uid": 1506}
    assert out.receipt.phase == "done" and CALLS == ["r-ok"] and VERIFY == ["r-ok"]
    assert env.saver.status("executor:r-ok") is None          # the synchronous part doesn't touch the checkpointer


def test_not_effective_is_failed_and_never_retried(env):
    # Red if: "read as not effective" also retries with backoff / is recorded unknown; or tick picks it up and reads again
    out = run(env.ex, "w.noeff", "r-noeff")
    assert out.status == "failed" and "did not take effect" in out.receipt.error
    tick_until(env, 70, step=5)
    assert VERIFY == ["r-noeff"] and CALLS == ["r-noeff"] and env.notes == []


def test_legacy_false_stays_unknown_without_retry(env):
    # Red if: the old form (False, …) is judged "not effective" = failed (looks unsent → resend), or retried as a readback error
    out = run(env.ex, "w.false", "r-false")
    assert out.status == "unknown" and "don't rerun" in out.message
    tick_until(env, 10)
    assert VERIFY == ["r-false"]


@pytest.mark.rule_fixture("safety.write-needs-readback")
def test_effect_failures_keep_old_semantics(env):
    # Red if: BeforeEffectError isn't failed / other handler exceptions aren't unknown / readback runs after an exception
    assert run(env.ex, "w.before", "r-b").status == "failed"
    out = run(env.ex, "w.after", "r-a")
    assert out.status == "unknown" and VERIFY == []
    again = run(env.ex, "w.after", "r-a")                    # outcome unknown → asking again doesn't rerun
    assert again.receipt.replayed and CALLS == ["r-b", "r-a"]


# ---------------------------------------------------------------- readback error → backoff re-read

def test_readback_error_then_ok_becomes_succeeded_and_tells_alex(env):
    # Red if: a readback error reports unknown at once / handler reruns while waiting / once verified, Alex isn't told in the original topic
    FLAKY["fail"] = 2
    origin = {"bot": "elsa", "message_id": "om_abc"}
    out = run(env.ex, "w.flaky", "fs-jamie", origin=origin)
    assert out.status == "unknown" and out.pending and out.as_dict()["pending"] is True   # external contract unchanged: unknown = ⛔ rerun
    def hm(d):
        return d.astimezone(home_tz()).strftime("%H:%M")
    assert "don't resend" in out.message and f"next {hm(T0 + timedelta(minutes=1))}" in out.message
    assert f"verdict by {hm(T0 + timedelta(hours=1))}" in out.message
    rec = env.ex.store.get("fs-jamie")
    assert rec.phase == "wait" and rec.attempts == 1 and rec.origin == origin
    assert rec.next_at == (T0 + timedelta(minutes=1)).isoformat()
    assert env.saver.status("executor:fs-jamie") == "interrupted"      # waiting in the checkpoint
    tick_until(env, 1)                                     # +1 min: 2nd readback fails too → wait until +6
    rec = env.ex.store.get("fs-jamie")
    assert rec.status == "running" and rec.attempts == 2 and rec.next_at == (T0 + timedelta(minutes=6)).isoformat()
    tick_until(env, 5)                                     # +6 min: read
    rec = env.ex.store.get("fs-jamie")
    assert rec.status == "succeeded" and rec.verify["sent_uid"] == 1506 and rec.phase == "done"
    assert CALLS == ["fs-jamie"] and len(VERIFY) == 3
    assert env.notes == [("w.flaky", "fs-jamie", "succeeded")]
    assert env.saver.status("executor:fs-jamie") == "done"
    tick_until(env, 10)                                    # tick doesn't touch it once closed
    assert len(VERIFY) == 3 and len(env.notes) == 1


def test_readback_error_for_an_hour_ends_unknown_with_backoff_schedule(env):
    # Red if: gaps aren't 1, 5, 10, 15, 20… / still reading after 1 hour / not closed unknown when due / handler called again after N failed readbacks
    out = run(env.ex, "w.down", "r-down")
    assert out.status == "unknown" and out.pending
    seen = []
    for _ in range(80):
        env.clock.go(1)
        before = len(VERIFY)
        WF.tick(env.mk())
        if len(VERIFY) > before:
            seen.append(int((env.clock.t - T0).total_seconds() // 60))
    assert seen == [1, 6, 16, 31, 51, 60]
    rec = env.ex.store.get("r-down")
    assert rec.status == "unknown" and "readback error" in rec.error and rec.attempts == 7
    assert CALLS == ["r-down"]                              # effect node always 1
    assert env.notes == [("w.down", "r-down", "unknown")]


@pytest.mark.parametrize("window,reads", [(0, [0]), (2, [0, 1, 2])])
def test_short_window_capability(env, window, reads):
    # Red if: the capability's registered readback window is ignored (capabilities where late readback is pointless also wait 1h) / window hardcoded in the graph
    cap = {0: "w.short", 2: "w.two"}[window]
    out = run(env.ex, cap, f"r-{window}")
    minutes = [0]
    for _ in range(10):
        env.clock.go(1)
        before = len(VERIFY)
        WF.tick(env.mk())
        if len(VERIFY) > before:
            minutes.append(int((env.clock.t - T0).total_seconds() // 60))
    assert minutes == reads
    assert env.ex.store.get(f"r-{window}").status == "unknown"
    assert out.status == "unknown" and out.pending == (window > 0)


def test_restart_mid_wait_resumes_from_checkpoint(env):
    # Red if: wait state only lives in process (lost on process / code change) / resume skips the checkpoint / resume calls the handler again
    FLAKY["fail"] = 1
    assert run(env.ex, "w.flaky", "r-restart").pending
    del env.ex                                              # process gone: the new one only has the same receipt DB + the same "PG"
    env.clock.go(1)
    out = WF.tick(env.mk())
    assert out["resumed"] == ["r-restart"]
    assert env.mk().store.get("r-restart").status == "succeeded" and CALLS == ["r-restart"]


def test_crash_inside_readback_is_picked_up_without_rerunning_effect(env):
    # Red if: a crash inside readback (running + phase=readback) is recorded unknown by recover_stale and never re-read, or tick doesn't accept it
    FLAKY["fail"] = 0
    st = env.ex.store
    st.begin(request_id="r-crash", capability="w.flaky", kind="write", params={"name": "a@b.c"}, params_hash="h",
             actor="alex", principal="cli:alex")
    st.save_result("r-crash", {"message_id": "<r-crash@x>", "to": "a@b.c"})
    st.set_flow("r-crash", phase="readback", effect_at=T0.isoformat(), deadline_at=(T0 + timedelta(hours=1)).isoformat())
    st.db.execute("update receipts set updated_at=? where request_id=?", ("2026-01-01T00:00:00+00:00", "r-crash"))
    env.clock.go(2)
    out = WF.tick(env.mk())
    assert "r-crash" in out["fresh"]
    assert st.get("r-crash").status == "succeeded" and CALLS == []


def test_no_tick_host_or_pg_down_is_unknown_now_with_recheck_hint(env):
    # Red if: nobody on this machine will ever re-read (no tick registered / PG unreachable) yet it says it will → receipt running forever, Alex waits in vain
    for ex, rid in ((env.mk(can_wait=False), "r-nowait"), (env.mk(checkpointer=broken_cp), "r-nopg")):
        out = run(ex, "w.down", rid)
        assert out.status == "unknown" and not out.pending
        assert f"readback recheck {rid}" in out.message and "don't resend" in out.message
        assert ex.store.get(rid).phase == "done"


def test_tick_without_pg_still_reads_back(env):
    # Red if: with PG unreachable a tick round does nothing (readable receipts not closed either)
    FLAKY["fail"] = 1
    assert run(env.ex, "w.flaky", "r-nopg-tick").pending
    env.clock.go(1)
    out = WF.tick(env.mk(checkpointer=broken_cp))
    assert out["nodurable"] == ["r-nopg-tick"] and "pg_error" in out
    assert env.ex.store.get("r-nopg-tick").status == "succeeded"


def test_tick_is_single_flight(env):
    # Red if: two ticks run the same receipts at once (double readback / double notify)
    import fcntl
    env.tmp.joinpath("locks").mkdir(exist_ok=True)
    with (env.tmp / "locks" / "readback-tick.lock").open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        assert WF.tick(env.mk()) .get("busy") is True


def test_replay_while_waiting_does_not_rerun(env):
    # Red if: the same request_id arriving again while waiting calls the handler again
    FLAKY["fail"] = 5
    run(env.ex, "w.flaky", "r-replay")
    again = run(env.ex, "w.flaky", "r-replay")
    assert again.receipt.replayed and again.status == "unknown" and again.pending and "don't resend" in again.message
    assert CALLS == ["r-replay"]


# ---------------------------------------------------------------- later re-judgement / crash recovery

def test_recheck_regrades_old_unknown_receipt(env):
    # Red if: recheck reruns the handler / also rewrites succeeded receipts / doesn't become succeeded once read
    st = env.ex.store
    st.begin(request_id="fs-d53ac", capability="w.flaky", kind="write", params={"name": "jamie@example.com"},
             params_hash="h", actor="alex", principal="feishu:ou_x")
    st.finish("fs-d53ac", "unknown", result={"message_id": "<fs-d53ac@x>", "to": "jamie@example.com"},
              verify={"error": "RuntimeError: psql rc=-2"}, error="readback did not confirm the effect")
    assert WF.recheck(env.ex, "fs-d53ac")[0] == "succeeded"
    rec = st.get("fs-d53ac")
    assert rec.status == "succeeded" and rec.verify["sent_uid"] == 1506 and CALLS == []
    assert WF.recheck(env.ex, "fs-d53ac")[0] == "rejected"   # already succeeded is left alone
    FLAKY["fail"] = 1
    st.begin(request_id="r-still", capability="w.flaky", kind="write", params={"name": "x@y.z"}, params_hash="h",
             actor="alex", principal="cli:alex")
    st.finish("r-still", "unknown", result={"message_id": "<r-still@x>"})
    assert WF.recheck(env.ex, "r-still")[0] == "unknown" and env.notes == []    # still unreadable: stays unknown, one read, no waiting
    assert "recheck still can't read back" in st.get("r-still").error


@pytest.mark.parametrize("tick", [True, False])
def test_recover_stale_by_phase(tmp_path, tick):
    # Red if: a crash before the handler is recorded unknown (no side effect) / with tick, a crash in readback / handover goes straight to unknown /
    # waiting ones are silently closed (Alex was promised "by HH:MM in the topic") / a machine without tick turns them into wait (running forever)
    st = Store(tmp_path / "s.db")
    for rid, phase in (("p", "prepare"), ("e", "effect"), ("rb", "readback"), ("ho", "handover"), ("w", "wait"),
                       ("old", None)):
        st.begin(request_id=rid, capability="c", kind="write", params={}, params_hash="h", actor="alex", principal="cli:k")
        if phase:
            st.set_flow(rid, phase=phase, deadline_at=(T0 - timedelta(hours=2)).isoformat())
    st.recover_stale("9999-01-01T00:00:00+00:00", now=T0, tick=tick)
    got = {r: st.get(r).status for r in ("p", "e", "rb", "ho", "w", "old")}
    later = "running" if tick else "unknown"
    assert got == {"p": "failed", "e": "unknown", "rb": later, "ho": later, "w": later, "old": "unknown"}
    if tick:
        assert st.get("rb").phase == st.get("ho").phase == "wait" and st.get("rb").next_at == T0.isoformat()
        assert st.get("w").next_at is None            # waiting ones untouched (not pulled forward to "now")


def test_sync_park_is_handover_not_visible_to_tick(env):
    # Red if: the receipt is marked wait already when the sync part stops — a readback over 1 min leaves next_at past, tick and the executor's handover grab the same row
    from gideon.core.executor import Context
    st = env.ex.store
    st.begin(request_id="r-ho", capability="w.down", kind="write", params={"name": "a"}, params_hash="h",
             actor="alex", principal="cli:k")
    st.set_flow("r-ho", phase="readback", effect_at=T0.isoformat(), deadline_at=(T0 + timedelta(hours=1)).isoformat(),
                attempts=1)
    ctx = Context(registry=env.reg, actor="alex", principal="cli:k", request_id="r-ho")
    WF.WriteFlow(env.reg.capability("w.down"), {}, ctx, st, env.clock).park({"mode": "run", "attempts": 1})
    assert st.get("r-ho").phase == "handover"
    assert st.waiting(now_iso="2099-01-01T00:00:00+00:00", stuck_before_iso="2000-01-01T00:00:00+00:00") == []


def test_tick_down_for_hours_still_tells_alex(env):
    # Red if: tick stopped past the readback deadline and recovery (or recover in any bin/gideon run) silently closes waiting ones as unknown without telling Alex
    run(env.ex, "w.down", "r-late", origin={"bot": "elsa", "message_id": "om_x"})
    env.clock.go(180)
    env.ex.recover()
    WF.tick(env.mk())
    rec = env.ex.store.get("r-late")
    assert rec.status == "unknown" and env.notes == [("w.down", "r-late", "unknown")] and CALLS == ["r-late"]


def test_settle_never_overwrites_or_renotifies_a_receipt_someone_else_closed(env):
    # Red if: handover / tick wrap-up ignores the current receipt and overwrites another process's succeeded with unknown, or pushes again
    FLAKY["fail"] = 1
    run(env.ex, "w.flaky", "r-race")
    st = env.ex.store
    st.finish("r-race", "succeeded", result=st.get("r-race").result)       # another process closed it first
    st.set_flow("r-race", phase="wait")
    st.db.execute("update receipts set status='running' where request_id='r-race'")
    flow = WF.flow_for(env.mk(), st.get("r-race"))
    st.db.execute("update receipts set status='succeeded' where request_id='r-race'")
    assert flow.settle({"mode": "tick", "outcome": "unknown"}) == {"outcome": "succeeded", "settled": False}
    assert WF.WriteFlow.after_settle({"mode": "tick", "settled": False}) == "quiet"
    assert st.get("r-race").status == "succeeded"


def test_notify_capability_never_notifies_about_itself(env):
    # Red if: notify.owner_push's own unverified readback pushes a readback notification — chains when the channel is broken
    from gideon.core.executor import Context
    from gideon.core.store import Receipt
    cap = C.load().capability("notify.owner_push")
    seen = []
    flow = WF.WriteFlow(cap, {}, Context(registry=env.reg, actor="alex", principal="cli:k", request_id="n1"),
                        env.ex.store, env.clock, notify=lambda *a: seen.append(a) or "ok")
    flow._rec = lambda: Receipt(request_id="n1", capability=cap.id, kind="write", params={}, actor="w", principal="p",
                                status="unknown", created_at="", updated_at="")
    assert flow.tell({"outcome": "unknown"}) == {} and seen == []


def test_handover_lost_to_tick_counts_as_handed(env, monkeypatch):
    # Red if: tick is running the same thread while handing over to PG (thread lock held) → the executor treats it as failed handover and closes unknown,
    # while tick's successful readback pushes "sent" — two contradicting messages
    class Busy:
        def __getattr__(self, name):
            return getattr(FG, name)

        @staticmethod
        def run_thread(*a, **k):
            raise FG.FlowError("executor:r-busy is running elsewhere (one at a time per thread)")
    monkeypatch.setattr(WF, "FG", Busy())
    out = run(env.ex, "w.down", "r-busy")
    rec = env.ex.store.get("r-busy")
    assert out.pending and rec.status == "running" and rec.phase == "wait"     # left to tick to keep reading as wait


def test_resumed_run_that_died_midway_continues_from_snapshot(env, monkeypatch):
    # Red if: tick resumes by the thread registry (still says interrupted) but the snapshot's interrupt was consumed and stopped at readback
    # (process killed mid-resume) → every round raises FlowError, receipt running forever, Alex never gets a verdict
    FLAKY["fail"] = 1
    run(env.ex, "w.flaky", "r-die")
    env.clock.go(1)
    real = WF.WriteFlow.readback

    def die(self, state):
        raise KeyboardInterrupt("tick process killed")
    monkeypatch.setattr(WF.WriteFlow, "readback", die)
    with pytest.raises(KeyboardInterrupt):
        WF.tick(env.mk())
    monkeypatch.setattr(WF.WriteFlow, "readback", real)
    env.saver.mark("executor:r-die", "interrupted", None)   # the registry had no time to record, still interrupted
    st = env.ex.store
    st.db.execute("update receipts set updated_at='2026-01-01T00:00:00+00:00' where request_id='r-die'")
    env.clock.go(20)
    out = WF.tick(env.mk())
    assert out["errors"] == {} and "r-die" in out["fresh"]
    assert st.get("r-die").status == "succeeded" and CALLS == ["r-die"]


def test_run_mode_skips_handler_if_receipt_was_closed_while_waiting_for_lock(env):
    # Red if: recover closes the receipt unknown while waiting >30 min for the capability lock, then the handler is still called — really sent but no result
    from gideon.core.executor import Context
    st = env.ex.store
    st.begin(request_id="r-lock", capability="w.ok", kind="write", params={"name": "a"}, params_hash="h",
             actor="alex", principal="cli:k")
    st.finish("r-lock", "unknown", error="process interrupted, result unconfirmed")
    ctx = Context(registry=env.reg, actor="alex", principal="cli:k", request_id="r-lock")
    st_, msg, pending = WF.run_write(env.ex, env.reg.capability("w.ok"), {"name": "a"}, ctx)
    assert st_ == "unknown" and not pending and CALLS == []


def test_old_database_gets_flow_columns(tmp_path):
    # Red if: opening an old DB (no phase etc. columns) blows up, or old rows don't read as "old semantics"
    import sqlite3
    db = tmp_path / "old.db"
    c = sqlite3.connect(db)
    c.executescript("create table receipts (request_id text primary key, capability text not null, kind text not null,"
                    " params_hash text not null, params_json text not null, actor text not null, principal text not null,"
                    " status text not null, created_at text not null, updated_at text not null, result_json text,"
                    " verify_json text, error text);"
                    "insert into receipts values ('x','c','write','h','{}','a','p','unknown','t','t',null,null,'');")
    c.commit()
    c.close()
    rec = Store(db).get("x")
    assert rec.phase is None and rec.attempts == 0 and rec.origin is None


# ---------------------------------------------------------------- the graph itself

def _app():
    from gideon.core.executor import Context
    reg = make_reg_cached()
    cap = reg.capability("w.ok")
    ctx = Context(registry=reg, actor="alex", principal="cli:k", request_id="x")
    return WF.WriteFlow(cap, {}, ctx, Store.__new__(Store), lambda: T0).build()


_REG: dict = {}


def make_reg_cached():
    if "reg" not in _REG:
        import tempfile
        _REG["reg"] = make_reg(Path(tempfile.mkdtemp()))
    return _REG["reg"]


def _reach(app, src):
    """Nodes reachable from src along all edges (fixed + conditional)."""
    nxt: dict = {}
    for a, b in app.builder.edges:
        nxt.setdefault(a, set()).add(b)
    for a, br in app.builder.branches.items():
        for spec in br.values():
            nxt.setdefault(a, set()).update((spec.ends or {}).values())
    seen, todo = set(), [src]
    while todo:
        n = todo.pop()
        for m in nxt.get(n, ()):
            if m not in seen:
                seen.add(m)
                todo.append(m)
    return seen


def test_no_edge_back_from_readback_to_effect():
    # Red if: an edge readback → effect is added (directly or via wait / park / settle) — a failed readback would rerun the side effect
    # (bl-a1e00a70: the only way back to effect is requeue_* for failure before writing, only from effect itself, ⛔ reachable from readback-side nodes)
    app = _app()
    for n in ("readback", "wait", "park", "settle", "tell"):
        assert "effect" not in _reach(app, n), n
    assert _reach(app, "prepare") >= {"effect", "readback", "wait", "park", "settle", "tell", "requeue_wait", "requeue_park"}
    assert "effect" in _reach(app, "requeue_wait") and "effect" not in _reach(app, "requeue_park")      # requeue_wait is entered only via effect's pre-write failure
    assert "requeue_wait" not in _reach(app, "readback") and "requeue_park" not in _reach(app, "readback")


def test_graph_matches_design_doc():
    # Red if: the graph changes but the flow diagram in the docs doesn't
    assert FG.doc_problem(_app(), ROOT / "docs/design/executor-writeflow.md", "executor-write") is None


ROUTES = [  # (source, state, destination) — one per label
    ("prepare", {"verdict": "no_handler", "mode": "run"}, "settle"),
    ("prepare", {"verdict": "already", "mode": "tick"}, FG.END),
    ("prepare", {"verdict": "fresh", "mode": "run"}, "effect"),
    ("prepare", {"verdict": "due", "mode": "tick", "durable": True}, "readback"),
    ("prepare", {"verdict": "not_due", "mode": "tick", "durable": False}, "readback"),
    ("prepare", {"verdict": "recheck", "mode": "recheck"}, "readback"),
    ("prepare", {"verdict": "not_due", "mode": "tick", "durable": True}, "wait"),
    ("prepare", {"verdict": "due", "mode": "tick", "durable": True, "retry": True}, "effect"),             # redo when due after failing before the write
    ("prepare", {"verdict": "not_due", "mode": "tick", "durable": True, "retry": True}, "requeue_wait"),
    ("prepare", {"verdict": "not_due", "mode": "tick", "durable": False, "retry": True}, "effect"),
    ("requeue_wait", {"verdict": "resumed"}, "effect"),
    ("requeue_wait", {"verdict": "stale"}, FG.END),
    ("effect", {"verdict": "requeue", "durable": True}, "requeue_wait"),
    ("effect", {"verdict": "requeue", "durable": False}, "requeue_park"),
    ("effect", {"verdict": "returned"}, "readback"),
    ("effect", {"verdict": "before_effect"}, "settle"),
    ("effect", {"verdict": "effect_error"}, "settle"),
    ("readback", {"verdict": "ok"}, "settle"),
    ("readback", {"verdict": "not_effective"}, "settle"),
    ("readback", {"verdict": "undetermined"}, "settle"),
    ("readback", {"verdict": "gave_up"}, "settle"),
    ("readback", {"verdict": "error", "durable": True}, "wait"),
    ("readback", {"verdict": "error", "durable": False}, "park"),
    ("settle", {"mode": "tick", "settled": True}, "tell"),
    ("settle", {"mode": "tick", "settled": False}, FG.END),
    ("settle", {"mode": "run", "settled": True}, FG.END),
    ("settle", {"mode": "recheck"}, FG.END),
]


@pytest.mark.parametrize("src,state,dst", ROUTES)
def test_each_route(src, state, dst):
    # Red if: any conditional edge changes destination (e.g. readback error with a checkpointer goes to park → nobody resumes)
    assert FG.route(_app(), src, state) == dst


def test_every_label_has_a_route_test():
    # Red if: a conditional edge label is added to the graph but not locked in ROUTES
    app = _app()
    labels = {(src, lab) for src, br in app.builder.branches.items() for spec in br.values() for lab in spec.ends}
    covered = set()
    for src, state, _dst in ROUTES:
        fn = {"prepare": WF.WriteFlow.after_prepare, "effect": WF.WriteFlow.after_effect,
              "readback": WF.WriteFlow.after_readback, "settle": WF.WriteFlow.after_settle,
              "requeue_wait": WF.WriteFlow.after_requeue}[src]
        covered.add((src, fn(state)))
    assert labels == covered


# ---------------------------------------------------------------- small pieces

def test_backoff_numbers():
    # Red if: gaps / cumulation change (1, 5, 10, 15, 20…, at most 1 hour total)
    assert [WF.gap_minutes(n) for n in range(1, 7)] == [1, 5, 10, 15, 20, 25]
    assert [WF.offset_minutes(n) for n in range(1, 6)] == [1, 6, 16, 31, 51]
    assert WF.DEFAULT_WINDOW_MIN == 60


def test_thread_id_from_request_id():
    # Red if: a request_id with colons / too long is concatenated into thread_id as is (graphpg refuses, the write graph can't hand over)
    assert FG.thread_config(WF.FLOW, WF.thread_biz("fs-d53ac0465143400425195d7a44e6127e"))["configurable"]["thread_id"] \
        == "executor:fs-d53ac0465143400425195d7a44e6127e"
    for rid in ("killswitch:om_1:recover", "x" * 300):
        b = WF.thread_biz(rid)
        assert b.startswith("h-") and FG.thread_config(WF.FLOW, b)
    assert WF.thread_biz("a:b") != WF.thread_biz("a:c")


def test_compose_never_urges_resend():
    # Red if: the delayed notice urges Alex to resend / success without a topic disturbs / doesn't say "sent" and how to check
    reg = make_reg_cached()
    cap = reg.capability("w.flaky")
    from gideon.core.store import Receipt
    rec = Receipt(request_id="fs-1", capability="w.flaky", kind="write", params={}, actor="alex", principal="p",
                  status="unknown", created_at="", updated_at="", error="readback error: IMAP", attempts=7,
                  deadline_at=T0.isoformat(), origin={"bot": "elsa", "message_id": "om_1"})
    t, b = WF.compose(cap, rec, "succeeded")
    assert "已发送" in t and "重发" not in b
    t, b = WF.compose(cap, rec, "unknown")
    assert "⛔ 别重发" in b and "去 Gmail 已发送里找" in b and "fs-1" in b
    assert b.count("重发") == 1
    rec.origin = None
    assert WF.compose(cap, rec, "succeeded") is None
    assert WF.compose(cap, rec, "unknown") is not None


def test_notify_owner_routes_by_origin_bot(monkeypatch):
    # Red if: the verdict of a question asked in Elsa's topic goes to the system bot / not to the topic / request_id differs each time (duplicate notices)
    from gideon import notifyclient
    sent = []
    monkeypatch.setattr(notifyclient, "push", lambda title, body, cat, rid, reply_to=None: sent.append((cat, rid, reply_to)) or "succeeded")
    cap = make_reg_cached().capability("w.flaky")
    from gideon.core.store import Receipt
    rec = Receipt(request_id="fs-1", capability="w.flaky", kind="write", params={}, actor="alex", principal="p",
                  status="succeeded", created_at="", updated_at="", origin={"bot": "elsa", "message_id": "om_abc"})
    WF.notify_owner(cap, rec, "succeeded")
    WF.notify_owner(cap, rec, "succeeded")
    assert sent[0][0] == "readback" and sent[0][2]["message_id"] == "om_abc" and sent[0][1] == sent[1][1]
    rec.origin = None
    WF.notify_owner(cap, rec, "unknown")
    assert sent[-1][0] == "readback.ops" and sent[-1][2] is None


def test_tick_hosts_from_services_registry():
    # Red if: the readback tick in services.toml (readback-tick-server) changes command / is removed / is rarer than every 2 min,
    # so the executor believes server can wait (receipts running forever) or reads long after due (every 2 min since bl-3aa55300)
    from gideon.dev import deploy as D
    from gideon.dev import svchealth as H
    sv = {s.id: s for s in D.load_services(ROOT)}["readback-tick-server"]
    assert sv.host == "server" and H.cron_period_sec(sv.schedule) <= 120 and sv.command.startswith(WF.TICK_CMD)
    assert "server" in WF.tick_hosts(ROOT) and "mac" not in WF.tick_hosts(ROOT)


@pytest.mark.rule_fixture("code.config-registry")
@pytest.mark.parametrize("bad", ["-1", "2000", '"30"', "true", "1.5"])
def test_config_rejects_bad_readback_window(tmp_path, bad):
    # Red if: a bad readback window registration (negative / over a day / string / bool / float) isn't reported, or a bare TypeError makes the hook fail open
    with pytest.raises(C.ConfigError, match="readback_window_min"):
        make_reg(tmp_path, _cap("w.bad", "h_write", "v_ok", f"readback_window_min = {bad}"))


def test_real_registry_short_windows():
    # Red if: announcement-type capabilities (late readback pointless) have no short window, so a readback error takes 1h to report
    reg = C.load()
    assert reg.capability("ha.say_room").readback_window_min == 0
    assert reg.capability("ha.echo_announce").readback_window_min == 0
    assert reg.capability("gmail.send_reply").readback_window_min is None


def test_effect_reentry_never_calls_handler_again(env):
    # Red if: effect node re-entry (died inside handler, re-entered from checkpoint) calls the handler again without checking receipt phase — side effect twice
    from gideon.core.executor import Context
    st = env.ex.store
    st.begin(request_id="r-re", capability="w.ok", kind="write", params={"name": "a"}, params_hash="h",
             actor="alex", principal="cli:k")
    st.set_flow("r-re", phase="effect")                     # it already entered the effect node before
    ctx = Context(registry=env.reg, actor="alex", principal="cli:k", request_id="r-re")
    flow = WF.WriteFlow(env.reg.capability("w.ok"), {"name": "a"}, ctx, st, env.clock)
    out = flow.effect({"request_id": "r-re", "mode": "run"})
    assert out["verdict"] == "effect_error" and out["outcome"] == "unknown" and CALLS == []


def test_can_wait_defaults_to_host_tick_registry(env, tmp_path):
    # Red if: without explicit can_wait it doesn't check whether this machine registered a readback tick — on mac a readback error says it will recheck though nobody will
    ex = Executor(env.reg, Store(tmp_path / "g2.db"), now=env.clock, lock_dir=tmp_path / "l2", host="mac",
                  checkpointer=saver_factory(env.saver), notify=lambda *a: "ok")
    out = run(ex, "w.down", "r-mac")
    assert out.status == "unknown" and "mac has no readback tick registered" in out.message
