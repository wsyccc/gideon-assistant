# -*- coding: utf-8 -*-
"""Test stand-ins for the agy pool flow: `AgyTicket` picking / quota hit / wrap-up without the pool (network sealed).

- `FakeFlow`: replaces `poolflow.Flow` (`start` / `report` / `reset`), returns `Step`s from a script; the last one repeats; after a quota hit (`limited` / `auth_failed`)
  it gives `after_limit` (default = the whole pool has no account, wait 9 hours);
- `FakePool`: `ticket_fn` for `AgyBackend` (a new `AgyTicket(flow=FakeFlow)` each time); `reports` = verdicts the pool got
  `(account id, ok / limited / auth_failed)`, `released` = tickets returned as failed / wrapped up, `starts` = the job name of each pick;
- `agy_io` fixture: pool write channels (`send_or_spool` / `flush_spool` / orphan registration) become local bookkeeping (use `pytest.mark.usefixtures("agy_io")`).

Shape of real replies: `tests/fixtures/pool_agy_shapes.json` (recorded from a real pool, credentials scrubbed); `tests/test_pool_agy.py` locks parsing to it.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from gideon.agents import poolagy as PA
from gideon.agents import poolclient as PC
from gideon.agents import poolflow as PF

SHAPES = json.loads((Path(__file__).parent / "fixtures" / "pool_agy_shapes.json").read_text(encoding="utf-8"))
NOW = 1_800_000_000.0
IO: dict[str, list] = {"closed": [], "outcomes": [], "abandoned": []}


def login_step(n: int = 1) -> PF.Step:
    """Ticket of the pool's agy login slot (real shape: an empty GEMINI_API_KEY in env = remove it)."""
    return PF.Step(PF.TICKET, flow="fl-agy", ticket=f"tk-login-{n}", account="google", account_id="agy:google", family="agy",
                   tier="subscription", model="gemini-4-neon", effort="high", env={"GEMINI_API_KEY": ""})


def key_step(*, promoted: bool = True, n: int = 1) -> PF.Step:
    """Gemini key slot: ⛔ paid (`promoted` = a gifted credit about to expire that the pool moved up, the only case it may be used)."""
    return PF.Step(PF.TICKET, flow="fl-agy", ticket=f"tk-key-{n}", account="gemini", account_id="agy-api:gemini", family="agy",
                   tier="paid", model="gemini-4-neon", effort="high", promoted=promoted, env={"GEMINI_API_KEY": "AIza-SECRET-KEY"})


def wait_step(until: float | None = NOW + 3 * 86400, reasons: dict | None = None) -> PF.Step:
    return PF.Step(PF.WAIT, flow="fl-agy", until=until,
                   reasons=reasons or {"agy:google": "Gemini 组额度用完,到 12-12 22:27", "agy-api:gemini": "调用方不允许付费"})      # Chinese by design: reasons as the account pool words them


class FakeFlow:
    def __init__(self, pool: "FakePool"):
        self.pool = pool
        self.flow = "fl-agy"
        self.outcome_deferred = False

    def start(self, *, site: str, category: str, task_id: str = "", orders=None, avoid=(), **_kw) -> PF.Step:
        self.pool.starts.append(task_id)
        self.pool.orders.append(orders)
        self.pool.avoids.append(tuple(avoid))
        step = self.pool.picks.pop(0) if len(self.pool.picks) > 1 else self.pool.picks[0]
        if isinstance(step, Exception):                  # an exception in the script = the pool is unreachable / errors on this pick
            raise PC.PoolUnreachable(f"test: pool unreachable({step})")
        return step

    def report(self, outcome: str, *, until=None, evidence=None, **_kw) -> PF.Step:
        self.pool.limited.append({"outcome": outcome, "until": until, "evidence": evidence})
        self.pool.reports.append((self.pool.holding or "agy:google", outcome))
        return self.pool.after_limit.pop(0) if len(self.pool.after_limit) > 1 else self.pool.after_limit[0]

    def reset(self) -> None:
        self.flow = "fl-agy"


class FakePool:
    """Fake pool: `start` hands out the given tickets in order (the last repeats), recording every pick / report / wrap-up."""

    def __init__(self, *picks: PF.Step, after_limit: list[PF.Step] | None = None):
        self.picks = list(picks) or [login_step()]
        self.after_limit = list(after_limit or [wait_step(NOW + 9 * 3600)])
        self.starts: list[str] = []
        self.orders: list = []
        self.avoids: list = []
        self.limited: list[dict] = []
        self.reports: list[tuple[str, str]] = []
        self.holding = ""

    @property
    def released(self) -> list[dict]:
        return [c for c in IO["closed"] if c["outcome"] == "failed"]

    def ticket(self, task=None, tier=None, **kw) -> PA.AgyTicket:
        t = PA.AgyTicket(site="gideon/agy", category="default", chain=["gemini-4-neon high"], task_id=getattr(task, "name", ""),
                         now=lambda: NOW, flow=FakeFlow(self), **kw)
        orig = t._take

        def take(step):
            ok = orig(step)
            self.holding = t.account if ok else ""
            return ok
        t._take = take
        ok = t.ok

        def ok_():
            if t.step is not None:
                self.reports.append((t.account, "ok"))
            ok()
        t.ok = ok_
        return t

    ticket_fn = ticket


def _mine(args: dict) -> bool:
    return args.get("flow") == "fl-agy" or str(args.get("ticket") or "").startswith(("tk-login", "tk-key"))


@pytest.fixture
def agy_io(monkeypatch):
    """Pool write channel: writes of agy stand-in tickets (`fl-agy` / `tk-login*` / `tk-key*`) go to local bookkeeping, others (claude stand-ins) pass through.
    `IO["closed"]` = flow_report wrap-ups / returns sent, `IO["outcomes"]` = reports without a ticket, `IO["abandoned"]` = abandoned."""
    for v in IO.values():
        v.clear()
    orig_send, orig_report = PC.send_or_spool, PC.flow_report

    def send(tool, args, **kw):
        if not _mine(dict(args)) and not (tool == "report_outcome" and str(args.get("account", "")).startswith("agy")):
            return orig_send(tool, args, **kw)
        IO["closed" if tool == "flow_report" else "outcomes"].append(dict(args))
        return {"sent": True}

    def report(args, **kw):
        if not _mine(dict(args)):
            return orig_report(args, **kw)
        IO["abandoned"].append(dict(args))
        return {}
    monkeypatch.setattr(PC, "send_or_spool", send)
    monkeypatch.setattr(PC, "flow_report", report)
    return IO
