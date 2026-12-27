# -*- coding: utf-8 -*-
"""Pool "ticket life cycle" client (bl-1a7fc3fa, `agents/poolflow.py`): reply parsing, env loading, Flow handle, orphan ticket reaping.

Reply shapes = `tests/fixtures/pool_flow_shapes.json` (recorded from a real pool 0.19.0, credentials scrubbed); stateful fake `tests/poolflowfake.py`.
Replay of SessionAuth / relay rate limits is in `tests/test_dispatch_server.py`.
"""
from __future__ import annotations

import copy
import json

import pytest

from gideon.agents import poolclient as PC
from gideon.agents import poolflow as PF
from tests.poolflowfake import SHAPES


def _with_env_file(env: dict, path) -> dict:
    env = copy.deepcopy(env)
    env["env_file"] = str(path)
    env["remote"]["env_file"] = str(path)
    env["result"]["env_file"] = str(path)
    return env


def test_parse_real_ticket_on_pool_host_reads_env_file(tmp_path):
    # Red if: on the pool host (pool_host) env_file isn't read in full (a child with empty env = whatever login the machine has) / empty values aren't set as keys / wrong ticket or account
    f = tmp_path / "pick.env"
    f.write_text("ANTHROPIC_API_KEY=\nCLAUDE_CODE_OAUTH_TOKEN=tok-xyz\nCLAUDE_CONFIG_DIR=/x\n", encoding="utf-8")
    step = PF.parse(_with_env_file(SHAPES["start_ticket_pool_host"], f))
    assert step.kind == PF.TICKET and step.is_ticket and step.usable
    assert step.account == "claude" and step.account_id == "claude:claude" and step.model == "claude-opus-5-5" and step.effort == "high"
    assert step.tier == "subscription" and step.family == "claude" and step.flow.startswith("fl-")
    assert step.env == {"ANTHROPIC_API_KEY": "", "CLAUDE_CODE_OAUTH_TOKEN": "tok-xyz", "CLAUDE_CONFIG_DIR": "/x"}
    assert "tok-xyz" not in repr(step)                     # no credentials in repr / logs


def test_parse_real_ticket_on_remote_machine_reads_files_listed_by_pool(tmp_path, monkeypatch):
    # Red if: another machine (server) doesn't read its own credential files per remote.env_from_files / `~/` not expanded locally / unreadable file still counts as an account
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / ".oauth-token").write_text("tok-from-file\n", encoding="utf-8")
    env = copy.deepcopy(SHAPES["start_ticket_remote_server"])
    assert env["remote"]["env_from_files"] == {"CLAUDE_CODE_OAUTH_TOKEN": "~/.claude/.oauth-token"}
    step = PF.parse(env)
    assert step.usable and step.env["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-from-file" and step.env["ANTHROPIC_API_KEY"] == ""
    (tmp_path / ".claude" / ".oauth-token").unlink()
    bad = PF.parse(env)
    assert bad.is_ticket and not bad.usable and "fleet-push" in bad.why and bad.env == {}


def test_parse_ticket_not_usable_remotely_is_flagged():
    # Red if: the pool says this slot can't be used here (key slot / agy shell) yet a child starts with it as a usable ticket
    env = copy.deepcopy(SHAPES["start_ticket_remote_server"])
    env["remote"].update(usable_remotely=False, why="this slot needs an API key (not sent to other machines)", env_from_files={})
    step = PF.parse(env)
    assert step.is_ticket and not step.usable and "API key" in step.why


def test_parse_real_wait_and_other_kinds():
    # Red if: "no account left" counts as having one / recovery time and per-account reasons are lost / abandon and wrap-up replies count as errors
    w = PF.parse(SHAPES["start_wait_all_avoided"])
    assert w.kind == PF.WAIT and w.until is None and w.reasons and w.flow.startswith("fl-") and not w.is_ticket
    timed = copy.deepcopy(SHAPES["start_wait_all_avoided"])
    timed["result"]["result"]["until"] = 1800000600.5
    assert PF.parse(timed).until == 1800000600.5
    assert PF.parse(SHAPES["report_abandoned"]).kind == PF.CLOSED
    assert PF.parse(SHAPES["report_failed_closed"]).kind == PF.CLOSED
    undefined = {"rc": 78, "result": {"flow": "fl-x", "status": "undefined", "result": {"kind": "undefined"}}}
    assert PF.parse(undefined).kind == PF.UNDEFINED
    assert PF.parse({"rc": 1, "result": {"flow": "fl-x", "status": "exhausted"}}).kind == PF.EXHAUSTED
    assert PF.parse({"rc": 0, "result": {"flow": "fl-x", "status": "duplicate"}}).kind == PF.DUPLICATE
    assert PF.parse({"rc": 0, "result": {}}).kind == PF.ERROR           # unrecognised = error, ⛔ treated as having an account


def test_fake_envelopes_keep_the_recorded_shapes(fakepool, tmp_path):
    # Red if: fake replies drift from recorded keys (green on the fake = false green on the real pool) / the real shape changes unnoticed (red after re-recording the fixture)
    start = fakepool.call("flow_start", {"site": "gideon/dispatch", "category": "claude"})
    real = SHAPES["start_ticket_pool_host"]
    assert set(start) == set(real) and set(start["result"]) == set(real["result"])
    assert set(start["remote"]) == set(real["remote"])
    fakepool.cool = {"claude_all": 9e18, "claude": 9e18}
    wait = fakepool.call("flow_start", {"site": "gideon/dispatch", "category": "claude"})
    assert set(wait) == set(SHAPES["start_wait_all_avoided"]) and set(wait["result"]["result"]) == set(SHAPES["start_wait_all_avoided"]["result"]["result"])


def test_flow_start_and_report_send_only_set_args(fakepool):
    # Red if: empty params (None / empty avoid) are sent to the pool (strict schema, additionalProperties=false) / an outcome is reported without the ticket id (pool rejects)
    f = PF.Flow(machine="friday")
    step = f.start(site="gideon/dispatch", category="claude", task_id="bl-1", orders={"version": 1, "sites": {}})
    assert step.is_ticket
    sent = dict(fakepool.calls[0][1])
    assert sent.pop("flow").startswith("gideon-")                      # flow id is chosen on this side: a lost response can still be recovered via flow_show
    assert sent == {"site": "gideon/dispatch", "category": "claude", "task_id": "bl-1", "orders": {"version": 1, "sites": {}}, "machine": "friday"}
    done = f.report("ok", usage={"input": 5}, cost_usd=0.5)
    assert done.kind == PF.CLOSED and fakepool.calls[1][1]["ticket"] == step.ticket
    assert fakepool.closed[0]["usage"] == {"input": 5}
    with pytest.raises(ValueError):
        f.report("surprise")


def test_flow_limited_report_swaps_and_keeps_new_ticket(fakepool):
    # Red if: the new ticket after a rate limit is not picked up (the next report names the old ticket -> pool says duplicate and does nothing)
    f = PF.Flow(machine="friday")
    first = f.start(site="gideon/dispatch", category="claude")
    second = f.report("limited", until=1800003600.0)
    assert second.is_ticket and second.account != first.account and f.ticket == second.ticket
    third = f.report("limited")
    assert third.kind == PF.WAIT and f.ticket == ""


def test_unreachable_pool_raises_to_caller(fakepool):
    # Red if: an unreachable pool is swallowed as "no account" / "has account" instead of raising for the caller to treat as temporarily none
    fakepool.down = True
    with pytest.raises(PC.PoolUnreachable):
        PF.Flow().start(site="gideon/dispatch", category="claude")


def test_reap_orphans_closes_only_dead_owner_tickets_without_running_children(fakepool, tmp_path):
    # Red if: a ticket whose opener died holds quota until TTL / a live opener's ticket is reaped / reaped while a model child still holds the shared lock /
    #          the reap record is lost when the pool is unreachable (nobody reaps it next time)
    from gideon import hostid as PH
    f = PF.Flow(machine="friday")
    dead = f.start(site="gideon/dispatch", category="claude")
    PF.record_open(dead, session_id="s-dead")
    alive = f.start(site="gideon/dispatch", category="claude")
    PF.record_open(alive, session_id="s-alive")

    def set_owner(ticket, owner):
        PF._update(lambda d: d[ticket].__setitem__("owner", owner))
    set_owner(dead.ticket, {"pid": 99999999, "host": PH.machine_name(), "worker_guard": True})
    import os
    set_owner(alive.ticket, {"pid": os.getpid(), "host": PH.machine_name()})

    assert PF.reap_orphans(dry_run=True)["reaped"][0]["ticket"] == dead.ticket and not fakepool.closed
    fakepool.down = True
    res = PF.reap_orphans()
    assert res["errors"] and dead.ticket in PF._load(PF.open_path())          # pool unreachable: the record stays
    fakepool.down = False
    res = PF.reap_orphans()
    assert [r["ticket"] for r in res["reaped"]] == [dead.ticket] and res["kept"] == 1
    assert fakepool.closed == [{"ticket": dead.ticket, "outcome": "failed", "usage": None, "cost_usd": 0}]
    assert set(PF._load(PF.open_path())) == {alive.ticket}


def test_reap_orphans_skips_ticket_whose_child_still_holds_the_lock(fakepool):
    # Red if: opener killed but the model child still runs (holding run_with_ticket's shared lock) and it is reaped as orphan -> quota released early, account picked away
    import fcntl
    import os
    from gideon import hostid as PH
    from gideon.agents import ticketproc as TP
    f = PF.Flow(machine="friday")
    t = f.start(site="gideon/dispatch", category="claude")
    PF.record_open(t, session_id="s")
    PF._update(lambda d: d[t.ticket].__setitem__("owner", {"pid": 99999999, "host": PH.machine_name(), "worker_guard": True}))
    worker = TP.worker_path(t.ticket, str(PF.open_path()))
    worker.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(worker, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)       # simulate the child still holding it
        assert PF.reap_orphans()["reaped"] == [] and not fakepool.closed
    finally:
        os.close(fd)
    assert [r["ticket"] for r in PF.reap_orphans()["reaped"]] == [t.ticket]


def test_machine_key_is_the_fleet_machine_id(monkeypatch):
    # Red if: machine is reported as a host name (pool treats it as "another machine", key / agy slots never granted) / unknown machine raises and breaks picking
    monkeypatch.setenv("GIDEON_HOST_ID", "friday")
    assert PF.machine_key() == "friday"
    monkeypatch.delenv("GIDEON_HOST_ID")
    monkeypatch.setattr("gideon.hostid.HOST_FILE", __import__("pathlib").Path("/nonexistent/host.toml"))
    monkeypatch.setattr("socket.gethostname", lambda: "somewhere-unknown")
    assert PF.machine_key() == ""


def test_reap_orphans_runs_in_one_process_at_a_time(fakepool):
    # Red if: concurrent dispatch / relay processes picking (each reaps) report the same orphan ticket failed twice
    import fcntl
    import os
    lock = PF.open_path()
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock) + ".reap.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        res = PF.reap_orphans()
        assert res.get("busy") is True and res["reaped"] == [] and not fakepool.calls
    finally:
        os.close(fd)
    assert "busy" not in PF.reap_orphans()


def test_flow_start_with_lost_response_recovers_the_ticket_via_flow_show(fakepool):
    # Red if: the request times out after the pool issued a ticket and we drop it as "no account" (quota held until TTL); we set the flow id so flow_show can recover it
    fakepool.drop_responses = 1
    f = PF.Flow(machine="friday")
    step = f.start(site="gideon/dispatch", category="claude")
    assert step.is_ticket and f.ticket == step.ticket and step.ticket in fakepool.tickets
    assert [t for t, _ in fakepool.calls] == ["flow_start", "flow_show"] and not PF._load(PF.open_path())


def test_flow_report_with_lost_response_returns_the_new_ticket(fakepool):
    # Red if: the rate-limit report's response is lost, the pool already cooled down and issued a new ticket; we treat it as unreachable and nobody claims the new one
    f = PF.Flow(machine="friday")
    first = f.start(site="gideon/dispatch", category="claude")
    fakepool.drop_responses = 1
    second = f.report("limited", until=1800003600.0)
    assert second.is_ticket and second.ticket != first.ticket and f.ticket == second.ticket
    assert set(fakepool.tickets) == {second.ticket}


def test_flow_start_with_unreachable_pool_records_lost_flow_and_reap_closes_it_later(fakepool):
    # Red if: pool unreachable but the request actually arrived (ticket open) and nothing is recorded -> nobody reaps; must queue it and return it unused once reachable after the grace period
    f = PF.Flow(machine="friday")
    fakepool.drop_responses = 1
    real_show = fakepool.call

    def down_after_start(tool, args=None, **kw):
        if tool == "flow_show":
            raise PC.PoolUnreachable("test: still unreachable")
        return real_show(tool, args, **kw)
    PC.call, orig = down_after_start, PC.call
    try:
        with pytest.raises(PC.PoolUnreachable):
            f.start(site="gideon/dispatch", category="claude")
    finally:
        PC.call = orig
    [row] = PF._load(PF.open_path()).values()
    assert row["lost"] is True and len(fakepool.tickets) == 1
    assert PF.reap_orphans()["reaped"] == []                          # untouched within the grace period (the opener is probably still recovering)
    PF._update(lambda d: [r.__setitem__("at", 0) for r in d.values()])
    res = PF.reap_orphans()
    assert len(res["reaped"]) == 1 and fakepool.tickets == {} and fakepool.closed[0]["outcome"] == "failed" and not PF._load(PF.open_path())


def test_reap_orphans_tool_error_drops_the_row_and_continues(fakepool):
    # Red if: break without dropping the row when the pool says a ticket is gone / closed (common past TTL) -> every later reap sticks there, later orphans never reaped
    from gideon import hostid as PH
    f = PF.Flow(machine="friday")
    a = f.start(site="gideon/dispatch", category="claude")
    PF.record_open(a, session_id="s1")
    b = f.start(site="gideon/dispatch", category="claude")
    PF.record_open(b, session_id="s2")
    for t in (a.ticket, b.ticket):
        PF._update(lambda d, t=t: d[t].__setitem__("owner", {"pid": 99999999, "host": PH.machine_name(), "worker_guard": True}))
    real = fakepool.call

    def first_gone(tool, args=None, **kw):
        if tool == "flow_report" and (args or {}).get("ticket") == a.ticket:
            raise PC.PoolToolError(tool, "ticket no longer exists")
        return real(tool, args, **kw)
    orig = PC.call
    PC.call = first_gone
    try:
        res = PF.reap_orphans()
    finally:
        PC.call = orig
    assert len(res["reaped"]) == 2 and not res["errors"] and res["dropped"][0]["ticket"] == a.ticket
    assert b.ticket not in fakepool.tickets and not PF._load(PF.open_path())


# ---- bl-9f66aef9: after a timeout, flow_show says none / old ticket / unreadable -> always queue for reaping; report path re-reports without duplicates ----

EVIDENCE = {"family": "claude", "account": "claude:claude_all", "outcome": "limited", "until": 1800003600.0}


def _patch_call(monkeypatch, fn):
    monkeypatch.setattr(PC, "call", fn)


def _age_lost_rows():
    PF._update(lambda d: [r.__setitem__("at", 0) for r in d.values()])


def test_flow_start_timeout_with_show_no_such_flow_still_records_lost(fakepool, monkeypatch):
    # Red if: start times out, flow_show says "no such flow", treated as not arrived and not queued -> if it is still in the pool's queue and issues a ticket later, nobody claims it (held to TTL)
    f = PF.Flow(machine="friday")
    real = fakepool.call

    def lost_before_processing(tool, args=None, **kw):
        if tool == "flow_start":
            raise PC.PoolUnreachable("test: timeout, pool had not processed it")
        return real(tool, args, **kw)
    _patch_call(monkeypatch, lost_before_processing)
    with pytest.raises(PC.PoolUnreachable):
        f.start(site="gideon/dispatch", category="claude")
    [row] = PF._load(PF.open_path()).values()
    assert row["lost"] is True and row["flow"] == f.flow
    fakepool._start({"site": "gideon/dispatch", "category": "claude", "flow": f.flow})     # the pool processes this request only now
    assert len(fakepool.tickets) == 1
    _patch_call(monkeypatch, real)
    assert PF.reap_orphans()["reaped"] == []                          # untouched within the grace period
    _age_lost_rows()
    assert len(PF.reap_orphans()["reaped"]) == 1 and fakepool.tickets == {} and not PF._load(PF.open_path())


def test_flow_start_timeout_with_unparseable_show_records_lost(fakepool, monkeypatch):
    # Red if: an unreadable flow_show reply (ERROR) is treated as "not arrived" and not queued
    f = PF.Flow(machine="friday")

    def garbled(tool, args=None, **kw):
        if tool == "flow_start":
            raise PC.PoolUnreachable("test: timeout")
        if tool == "flow_show":
            return {"rc": 0, "result": "???"}
        raise AssertionError(tool)
    _patch_call(monkeypatch, garbled)
    with pytest.raises(PC.PoolUnreachable):
        f.start(site="gideon/dispatch", category="claude")
    assert len(PF._load(PF.open_path())) == 1


def _timeout_report_setup(fakepool, monkeypatch, *, processed: bool, show: str):
    """report times out: processed = the pool actually handled it (cooldown + new ticket); show = old (old ticket) / gone (no such flow) / garbled (unreadable)."""
    f = PF.Flow(machine="friday")
    first = f.start(site="gideon/dispatch", category="claude")
    real = fakepool.call

    def faulty(tool, args=None, **kw):
        if tool == "flow_report":
            if processed:
                real(tool, args, **kw)
            raise PC.PoolUnreachable("test: response timeout")
        if tool == "flow_show":
            if show == "old":
                return fakepool._ticket_env(fakepool.flows[first.flow], fakepool.tickets[first.ticket]["account"], first.ticket)
            if show == "gone":
                raise PC.PoolToolError(tool, "no such flow")
            return {"rc": 0, "result": "???"}
        return real(tool, args, **kw)
    _patch_call(monkeypatch, faulty)
    return f, first, real


@pytest.mark.parametrize("show", ["old", "gone", "garbled"])
def test_flow_report_timeout_records_lost_whatever_show_says_and_defers_outcome(fakepool, monkeypatch, show):
    # Red if: after a report timeout, flow_show says old / none / unreadable and it isn't queued (the pool may process later, the new ticket unclaimed); the re-report isn't handed to the reap row
    f, first, _ = _timeout_report_setup(fakepool, monkeypatch, processed=False, show=show)
    with pytest.raises(PC.PoolUnreachable):
        f.report("limited", until=1800003600.0, evidence=EVIDENCE)
    [row] = PF._load(PF.open_path()).values()
    assert row["lost"] is True and row["old_ticket"] == first.ticket and row["evidence"] == EVIDENCE
    assert f.outcome_deferred is True
    f.reset()
    assert f.outcome_deferred is False


def test_flow_report_timeout_with_pool_down_records_lost_and_does_not_defer(fakepool):
    # Red if: with the pool fully unreachable (flow_show too) the re-report is postponed -> the account never cools and is picked again; then the caller re-reports at once (retry queue), the reap row has no evidence
    f = PF.Flow(machine="friday")
    first = f.start(site="gideon/dispatch", category="claude")
    fakepool.down = True
    with pytest.raises(PC.PoolUnreachable):
        f.report("limited", until=1800003600.0, evidence=EVIDENCE)
    [row] = PF._load(PF.open_path()).values()
    assert row["lost"] is True and row["old_ticket"] == first.ticket and "evidence" not in row and f.outcome_deferred is False


def test_reap_report_row_closed_by_callers_pending_settle_still_sends_outcome(fakepool, monkeypatch):
    # Red if: the caller's pending settlement closes the old ticket as failed first and the reaper drops the row on CLOSED -> when this report wasn't applied the account never cools and may be picked again
    f, first, real = _timeout_report_setup(fakepool, monkeypatch, processed=False, show="garbled")
    with pytest.raises(PC.PoolUnreachable):
        f.report("limited", until=1800003600.0, evidence=EVIDENCE)
    _patch_call(monkeypatch, real)
    real("flow_report", {"flow": f.flow, "ticket": first.ticket, "outcome": "failed", "cost_usd": 0})
    _age_lost_rows()
    assert len(PF.reap_orphans()["reaped"]) == 1 and [x["account"] for x in fakepool.limits] == ["claude_all"]


def test_reap_lost_row_with_unreadable_show_is_kept_until_max_age(fakepool, monkeypatch):
    # Red if: flow_show still unreadable after the grace period and the row is dropped (verification lost); keep it, give up and re-report once only past LOST_MAX_AGE_S
    f, first, real = _timeout_report_setup(fakepool, monkeypatch, processed=False, show="garbled")
    with pytest.raises(PC.PoolUnreachable):
        f.report("limited", until=1800003600.0, evidence=EVIDENCE)
    import time
    PF._update(lambda d: [r.__setitem__("at", time.time() - 120) for r in d.values()])      # past the grace period, not past max retention
    res = PF.reap_orphans()
    assert res["reaped"] == [] and not res["errors"] and len(PF._load(PF.open_path())) == 1 and fakepool.limits == []
    PF._update(lambda d: [r.__setitem__("at", 1.0) for r in d.values()])
    res = PF.reap_orphans()
    assert len(res["reaped"]) == 1 and len(fakepool.limits) == 1 and not PF._load(PF.open_path())


def test_reap_resend_outcome_auth_error_keeps_the_row(fakepool, monkeypatch):
    # Red if: the re-report was refused for the key and the reap row is dropped anyway -> the account fault is lost for good
    f, first, real = _timeout_report_setup(fakepool, monkeypatch, processed=False, show="old")
    with pytest.raises(PC.PoolUnreachable):
        f.report("limited", until=1800003600.0, evidence=EVIDENCE)

    def auth_denied(tool, args=None, **kw):
        if tool == "report_outcome":
            raise PC.PoolAuthError("test: key rejected")
        return real(tool, args, **kw)
    _patch_call(monkeypatch, auth_denied)
    _age_lost_rows()
    res = PF.reap_orphans()
    assert res["reaped"] == [] and res["errors"] and len(PF._load(PF.open_path())) == 1


def test_reap_report_row_not_used_by_pool_sends_outcome_once_and_does_not_reclose_old_ticket(fakepool, monkeypatch):
    # Red if: the reaper finds "still the old ticket" (report not applied) but skips report_outcome (no cooldown), or closes the old ticket again (caller's settlement did)
    f, first, real = _timeout_report_setup(fakepool, monkeypatch, processed=False, show="garbled")
    with pytest.raises(PC.PoolUnreachable):
        f.report("limited", until=1800003600.0, evidence=EVIDENCE)
    _patch_call(monkeypatch, real)
    assert PF.reap_orphans()["reaped"] == [] and fakepool.limits == []          # untouched within the grace period
    _age_lost_rows()
    assert len(PF.reap_orphans()["reaped"]) == 1
    assert [x["account"] for x in fakepool.limits] == ["claude_all"] and fakepool.closed == [] and first.ticket in fakepool.tickets
    assert not PF._load(PF.open_path())


def test_reap_report_row_pool_processed_closes_new_ticket_without_second_outcome(fakepool, monkeypatch):
    # Red if: the pool did process that report (cooled + new ticket) and the reaper reports again (double report), or misses the new ticket (unclaimed, holds quota)
    f, first, real = _timeout_report_setup(fakepool, monkeypatch, processed=True, show="garbled")
    with pytest.raises(PC.PoolUnreachable):
        f.report("limited", until=1800003600.0, evidence=EVIDENCE)
    n_limits = len(fakepool.limits)
    new = [t for t in fakepool.tickets if t != first.ticket]
    assert len(new) == 1
    _patch_call(monkeypatch, real)
    _age_lost_rows()
    assert len(PF.reap_orphans()["reaped"]) == 1
    assert [c["ticket"] for c in fakepool.closed] == new and len(fakepool.limits) == n_limits


def test_reap_report_row_pool_never_saw_flow_sends_outcome(fakepool, monkeypatch):
    # Red if: verifying finds no such flow (request never arrived) and report_outcome is skipped too, so the account never cools
    f, first, real = _timeout_report_setup(fakepool, monkeypatch, processed=False, show="gone")
    with pytest.raises(PC.PoolUnreachable):
        f.report("limited", until=1800003600.0, evidence=EVIDENCE)
    fakepool.flows.pop(f.flow)
    _patch_call(monkeypatch, real)
    _age_lost_rows()
    res = PF.reap_orphans()
    assert [x["account"] for x in fakepool.limits] == ["claude_all"] and res["dropped"] and not PF._load(PF.open_path())


def test_reap_unreadable_lost_row_does_not_block_rows_after_it(fakepool, monkeypatch):
    # Red if: one unreadable reap row ends the round early and blocks the healthy orphans behind it for up to 24h
    from gideon import hostid as PH
    f, first, real = _timeout_report_setup(fakepool, monkeypatch, processed=False, show="garbled")
    with pytest.raises(PC.PoolUnreachable):
        f.report("limited", until=1800003600.0, evidence=EVIDENCE)
    _patch_call(monkeypatch, real)
    g = PF.Flow(machine="friday")
    b = g.start(site="gideon/dispatch", category="claude")
    PF.record_open(b, session_id="s2")
    PF._update(lambda d: d[b.ticket].__setitem__("owner", {"pid": 99999999, "host": PH.machine_name(), "worker_guard": True}))

    def garbled_show(tool, args=None, **kw):
        return {"rc": 0, "result": "???"} if tool == "flow_show" and (args or {}).get("flow") == f.flow else real(tool, args, **kw)
    _patch_call(monkeypatch, garbled_show)
    import time
    PF._update(lambda d: [r.__setitem__("at", time.time() - 120) for r in d.values() if r.get("lost")])
    res = PF.reap_orphans()
    assert [r["ticket"] for r in res["reaped"]] == [b.ticket] and b.ticket not in fakepool.tickets


def test_flow_report_timeout_with_malformed_show_body_still_records_lost(fakepool, monkeypatch):
    # Red if: a malformed carry / reasons shape in flow_show makes parse raise TypeError, bypassing record_lost
    f = PF.Flow(machine="friday")
    f.start(site="gideon/dispatch", category="claude")
    real = fakepool.call

    def bad(tool, args=None, **kw):
        if tool == "flow_report":
            raise PC.PoolUnreachable("test: timeout")
        if tool == "flow_show":
            return {"rc": 75, "result": {"result": {"kind": "wait", "reasons": ["x"]}}}
        return real(tool, args, **kw)
    _patch_call(monkeypatch, bad)
    with pytest.raises(PC.PoolUnreachable):
        f.report("limited", evidence=EVIDENCE)
    assert [r for r in PF._load(PF.open_path()).values() if r.get("lost")]
