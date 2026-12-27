# -*- coding: utf-8 -*-
"""agy ticket / quota hit / slot swap via the pool flow (bl-b59399de, `agents/poolagy.py`): the pool is the only source of truth for cooldown / slot choice / `/usage`; Gideon only reports outcomes.

Reply shapes come from `tests/fixtures/pool_agy_shapes.json` (recorded from a real pool); the flow itself uses the stand-in in `tests/agyfake.py` (test seal).
"""
from __future__ import annotations

import json

import pytest

from gideon.agents import poolagy as PA
from gideon.agents import poolclient as PC
from gideon.agents import poolflow as PF
from tests import agyfake as AF

pytestmark = pytest.mark.usefixtures("agy_io")
NOW = AF.NOW


def _ticket(pool: AF.FakePool, **kw) -> PA.AgyTicket:
    return pool.ticket(task=None, **kw)


def test_real_agy_envelopes_parse_to_a_login_ticket_that_unsets_the_gemini_key(tmp_path):
    # Red if: a real reply (pool picks the login slot: empty GEMINI_API_KEY in env = remove it) parsed as a key slot / the "remove" key lost / family not agy /
    #           the remote variant (usable_remotely), seen when this machine calls over HTTP with machine, not recognized
    host = PF.parse(AF.SHAPES["start_ticket_login_pool_host"], with_env=False)
    assert host.is_ticket and host.family == "agy" and host.account_id == "agy:google" and host.tier == "subscription"
    assert host.model == "gemini-4-neon" and host.effort == "high" and host.promoted is False
    remote = AF.SHAPES["start_ticket_login_remote"]
    step = PF.parse(remote)
    assert step.is_ticket and step.usable and step.env == {"GEMINI_API_KEY": ""}          # empty value = key to remove (relay.apply_env)
    closed = PF.parse(AF.SHAPES["report_failed_closed_agy"])
    assert closed.kind == PF.CLOSED


def test_entry_splits_the_effort_suffix_and_orders_follow_the_tier():
    # Red if: a model name with effort (gemini-4-neon-high) handed to the pool as the "model" (unknown to it) / no default effort added / an unreadable tier not skipped
    assert PA.entry("gemini-4-neon-high") == "gemini-4-neon high"
    assert PA.entry("gemini-helium-medium") == "gemini-helium medium"
    assert PA.entry("gemini-4-neon", "low") == "gemini-4-neon low" and PA.entry("gemini-x") == "gemini-x high"
    chain = PA.tier_entries("dev", "default", "no-such-tier")
    assert chain and all(len(e.split()) == 2 for e in chain) and len(set(chain)) == len(chain)
    o = PA.inline_orders("gideon/agy", "review", ["gemini-4-neon high"])
    assert o["sites"]["gideon/agy#review"]["chain"] == ["gemini-4-neon high"]


def test_start_takes_a_login_ticket_and_reuses_it_until_closed():
    # Red if: another flow opened while holding a ticket (two in flight) / the login slot's "remove GEMINI_API_KEY" lost / a key treated as a login slot
    pool = AF.FakePool(AF.login_step())
    t = _ticket(pool)
    assert t.start() and t.state == PA.TICKET and t.account == "agy:google" and t.login and t.secrets == []
    assert t.env == {"GEMINI_API_KEY": ""} and t.start() and pool.starts == [""]
    t.ok()
    assert t.step is None and AF.IO["closed"][-1]["outcome"] == "ok" and AF.IO["closed"][-1]["ticket"] == "tk-login-1"


def test_paid_key_is_put_back_and_avoided_unless_promoted():
    # Red if: a ⛔ pay-per-use key slot is used (costs money) / not returned as failed + 0 cost / no avoid on repick / endless repick when the pool keeps giving keys
    pool = AF.FakePool(AF.key_step(promoted=False), AF.login_step())
    t = _ticket(pool)
    assert t.start() and t.account == "agy:google"
    assert pool.avoids == [(), ("agy-api:gemini",)] and "paid" in t.skipped[0]
    assert AF.IO["closed"][0] == {"flow": "fl-agy", "ticket": "tk-key-1", "outcome": "failed", "cost_usd": 0}
    only_paid = AF.FakePool(AF.key_step(promoted=False))
    t2 = _ticket(only_paid)
    assert not t2.start() and t2.state == PA.DOWN and "unusable on this machine" in t2.why and len(only_paid.starts) == PA.MAX_REPICK + 1
    promoted = _ticket(AF.FakePool(AF.key_step(promoted=True)))
    assert promoted.start() and promoted.secrets == ["AIza-SECRET-KEY"] and not promoted.login      # gifted credit about to expire may be used


def test_wait_records_pool_reasons_clamps_the_until_and_does_not_ask_again_before_it():
    # Red if: with no account the pool's recovery time is lost / keeps asking after a past recovery time (a flow each time) / the waiting flow not abandoned / the pool's wording lost
    pool = AF.FakePool(AF.wait_step(NOW - 5), AF.login_step())
    t = _ticket(pool)
    assert not t.start() and t.state == PA.WAIT and t.until == NOW + PA.MIN_WAIT_S and t.reset_at == NOW - 5
    assert "Gemini 组额度用完" in t.why and "agy:google" in t.reasons
    assert AF.IO["abandoned"] == [{"flow": "fl-agy", "outcome": "abandon"}]
    assert not t.start() and pool.starts == [""]                 # not due yet: don't ask again
    t.now = lambda: NOW + PA.MIN_WAIT_S + 1
    assert t.start() and t.account == "agy:google"


def test_limited_reports_the_pool_and_takes_the_cell_it_swaps_to():
    # Red if: a quota hit isn't reported / cooled locally instead of letting the pool swap / no new ticket after a swap (promoted key) / the reported time not clamped to at least 60 s ahead
    pool = AF.FakePool(AF.login_step(), after_limit=[AF.key_step(promoted=True)])
    t = _ticket(pool)
    t.start()
    assert t.limited(NOW + 10) is True and t.account == "agy-api:gemini"
    assert pool.limited == [{"outcome": "limited", "until": NOW + 60, "evidence": {"family": "agy", "account": "agy:google",
                                                                                     "outcome": "limited", "until": NOW + 60}}]
    pool2 = AF.FakePool(AF.login_step())
    t2 = _ticket(pool2)
    t2.start()
    assert t2.limited(None) is False and t2.state == PA.WAIT and t2.reset_at == NOW + 9 * 3600     # all full: the recovery time the pool gives
    assert pool2.limited[0]["until"] is None                      # no readable release time → report none, ⛔ a guess presented as fact
    assert t2.limited(None) is False                              # no ticket to report: no-op


def test_auth_failed_goes_to_the_pool_too():
    # Red if: an auth failure only recorded locally (the same slot picked next time)
    pool = AF.FakePool(AF.key_step(promoted=True), after_limit=[AF.login_step()])
    t = _ticket(pool)
    t.start()
    assert t.auth_failed() is True and t.account == "agy:google" and pool.limited[0]["outcome"] == "auth_failed"


def test_pool_down_is_unusable_not_a_local_guess_and_missed_report_is_spooled(monkeypatch):
    # Red if: pool unreachable yet the slot is guessed locally / an exception breaks the caller; old ticket not closed when the report fails / the account fault not re-sent (the pool picks that slot again);
    #           re-sent with the short name instead of the full account id
    class Down(AF.FakeFlow):
        def start(self, **kw):
            raise PC.PoolUnreachable("test: pool unreachable")
    pool = AF.FakePool()
    t = PA.AgyTicket(site="gideon/agy", category="default", chain=["gemini-4-neon high"], now=lambda: NOW, flow=Down(pool))
    assert not t.start() and t.state == PA.DOWN and "account pool unavailable" in t.why and t.until == NOW + PA.POOL_RETRY_S

    class NoReport(AF.FakeFlow):
        def report(self, outcome, **kw):
            raise PC.PoolUnreachable("test: pool unreachable")
    t2 = PA.AgyTicket(site="gideon/agy", category="default", chain=["gemini-4-neon high"], now=lambda: NOW, flow=NoReport(pool))
    assert t2.start() and t2.limited(NOW + 600) is False and t2.state == PA.DOWN
    assert AF.IO["closed"][-1]["outcome"] == "failed" and AF.IO["closed"][-1]["ticket"] == "tk-login-1"
    assert AF.IO["outcomes"] == [{"family": "agy", "account": "agy:google", "outcome": "limited", "until": NOW + 600}]


def test_release_puts_back_an_unused_ticket_free_and_a_used_one_without_a_zero_cost():
    # Red if: a probe / unused ticket not returned (stays in flight, gf-82d94147) / returned without 0 cost / a used ticket also written 0 cost (pool calibration undercounts)
    pool = AF.FakePool()
    t = _ticket(pool)
    t.start()
    t.release()
    assert AF.IO["closed"][-1] == {"flow": "fl-agy", "ticket": "tk-login-1", "outcome": "failed", "cost_usd": 0} and t.step is None
    t.release()                                                   # no ticket: no-op
    assert len(AF.IO["closed"]) == 1
    t2 = _ticket(pool)
    t2.start()
    t2.used = True
    t2.release()
    assert AF.IO["closed"][-1]["outcome"] == "failed" and AF.IO["closed"][-1]["cost_usd"] is None


def test_pool_refusing_the_close_keeps_the_open_row_for_orphan_reaping(monkeypatch):
    # Red if: the pool rejects the close and the in-flight record is still deleted (nobody reaps it, quota held until the pool TTL)
    forgot = []
    monkeypatch.setattr(PF, "forget", lambda t, **kw: forgot.append(t))

    def boom(tool, args, **kw):
        raise PC.PoolToolError(tool, "no such ticket")
    pool = AF.FakePool()
    t = _ticket(pool)
    t.start()
    monkeypatch.setattr(PC, "send_or_spool", boom)
    t.ok()
    assert t.step is None and forgot == []


def test_ready_probe_opens_no_lasting_ticket(tmp_path):
    # Red if: the agy_ready precheck ticket isn't returned (one in flight per dispatch tick, gf-82d94147); precheck says ready while the pool says Wait
    from gideon.dev import agydev as AD
    exe = tmp_path / "agy"
    exe.write_text("")
    pool = AF.FakePool()
    ok, why = AD.ready(str(exe), auth_factory=lambda: AD.AgySessionAuth(ticket=pool.ticket(task=None), leg=object(), task="_probe"))
    assert (ok, why) == (True, "") and AF.IO["closed"][-1]["outcome"] == "failed" and AF.IO["closed"][-1]["cost_usd"] == 0
    waiting = AF.FakePool(AF.wait_step(NOW + 7200))
    ok, why = AD.ready(str(exe), auth_factory=lambda: AD.AgySessionAuth(ticket=waiting.ticket(task=None), leg=object(), task="_probe",
                                                                       now=lambda: NOW))
    assert not ok and "Gemini 组额度用完" in why and "earliest" in why


def test_dispatch_closes_the_agy_ticket_ok_or_failed_after_the_session():
    # Red if: an agy dev session doesn't close its pool ticket (in flight until TTL) / success closed as failed / never started closed as ok
    from gideon.dev import agydev as AD
    from gideon.dev import dispatch as D
    pool = AF.FakePool()
    a = AD.AgySessionAuth(ticket=pool.ticket(task=None), leg=type("L", (), {"restored": lambda *x, **k: None})(), now=lambda: NOW)
    assert a.pick() is not None
    D._close_agy_ticket(a, ok=True)
    assert pool.reports == [("agy:google", "ok")] and a.ticket.step is None
    b = AD.AgySessionAuth(ticket=pool.ticket(task=None), leg=object(), now=lambda: NOW)
    b.pick()
    D._close_agy_ticket(b, ok=False)
    assert AF.IO["closed"][-1]["outcome"] == "failed" and AF.IO["closed"][-1]["cost_usd"] is None     # the session really started: no 0 cost
    D._close_agy_ticket(None, ok=True)
    D._close_agy_ticket(object(), ok=True)                        # not an agy account object: no-op


def test_legacy_importers_no_longer_list_agy_and_nothing_in_agents_reads_usage_locally():
    # Red if: agy.py imports model_accounts again / reads /usage locally / uses cooldown.py (all moved to the pool; LEGACY_IMPORTERS only shrinks)
    import ast
    from pathlib import Path
    assert "src/gideon/agents/agy.py" not in PC.LEGACY_IMPORTERS
    root = Path(PA.__file__).resolve().parents[3]
    for rel in ("src/gideon/agents/agy.py", "src/gideon/agents/poolagy.py", "src/gideon/dev/agydev.py"):
        tree = ast.parse((root / rel).read_text(encoding="utf-8"))
        mods = [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
        mods += [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        assert not any("model_accounts" in m or m.endswith("cooldown") for m in mods), rel
        assert not names & {"read_usage", "Cooldowns", "DEFAULT_LIMIT_S", "pool_pick", "pool_report"}, rel
    assert not (root / "src/gideon/agents/cooldown.py").exists()
    json.dumps(AF.SHAPES)


def test_write_tier_is_never_rerun_after_a_cell_swap_and_a_failed_spool_keeps_the_answer(tmp_path, monkeypatch):
    # Red if: write / device tiers rerun the whole task after a slot swap (writes may have happened, ⛔ repeated side effects); an OSError writing the pending queue at settlement
    #           drops the agy answer already in hand, and the runner burns the next tier
    from gideon.agents import agy as AG
    from gideon.agents.base import AgentTask
    from tests.test_agents_consult import OK_OUT, QUOTA_ERR, QUOTA_OUT, FakeRun
    exe = tmp_path / "agy"
    exe.write_text("#!/bin/sh\n")
    monkeypatch.setenv("GIDEON_AGY_BIN", str(exe))
    ws = tmp_path / "repo"
    ws.mkdir()
    pool = AF.FakePool(AF.login_step(), after_limit=[AF.key_step(promoted=True)])
    run = FakeRun((3, QUOTA_OUT, QUOTA_ERR), (0, OK_OUT, ""))
    b = AG.AgyBackend(run, now=lambda: NOW, hosts_fn=lambda: ["server"], here_fn=lambda: "server", ticket_fn=pool.ticket_fn,
                      leg=AG.Leg(base=tmp_path, now=lambda: NOW))
    att = b.run(AgentTask(name="w", prompt="p", tools="write", web=True), cwd=ws)
    assert att.status == "rate_limited" and len(run.calls) == 1
    assert AF.IO["closed"][-1]["ticket"] == "tk-key-1" and AF.IO["closed"][-1]["cost_usd"] == 0      # the swapped-in ticket is unused: return it
    pool2 = AF.FakePool(AF.login_step())

    def boom(tool, args, **kw):
        raise OSError("disk full")
    monkeypatch.setattr(PC, "send_or_spool", boom)
    b2 = AG.AgyBackend(FakeRun((0, OK_OUT, "")), now=lambda: NOW, hosts_fn=lambda: ["server"], here_fn=lambda: "server",
                       ticket_fn=pool2.ticket_fn, leg=AG.Leg(base=tmp_path / "l2", now=lambda: NOW))
    att2, text = b2.run(AgentTask(name="w", prompt="p", web=True))
    assert att2.status == "ok" and json.loads(text)["answer"] == "数据点"


def test_dev_session_orders_only_the_model_it_will_run():
    # Red if: the dev session's order includes a second slot (the pool may ticket it while the session still starts --model agy.dev, so usage / limits are booked on the wrong model group)
    from gideon.dev import agydev as AD
    a = AD.AgySessionAuth(task="bl-x")
    chain = a.ticket._orders()["sites"]["gideon/agy-dev#dev"]["chain"]
    assert chain == PA.tier_entries("dev", "default")[:1] and len(chain) == 1
