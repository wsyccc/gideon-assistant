# -*- coding: utf-8 -*-
"""agy account picking / quota hits / slot switching via the pool's flow: one agy task = one pool flow (`flow_start` → run →
on quota `flow_report limited` → finish `ok / failed`), shared by `agy.py` (runner tier) and `dev/agydev.py` (dev / consult sessions).

Gideon supplies only business preferences (which model: tier `agy.<tier>`, `config/models.toml`) and "⛔ pay-per-use"; slot choice (login / Gemini key), `/usage` reads,
quota cooldown and switching are all the pool's. ⛔ import `model_accounts`, ⛔ read `/usage` locally, ⛔ local cooldown / rotation.

- `AgyTicket.start()` takes a ticket: the pool gives a slot → `env` (login slot: empty `GEMINI_API_KEY` = remove it; key slot carries the key, only into the local child).
  No account at all (pool wait) → `state == WAIT`, `until` / `reasons` verbatim from the pool; unreachable / refused → `state == DOWN` (⛔ local fallback, ⛔ guessing a slot).
- `limited(until)` / `auth_failed()`: only report to the pool, which cools the slot and returns a new ticket (`True` = now holding the new one) or wait.
- `ok()` / `release()` finish; a ticket that never started agy = returned as `failed` with 0 cost. Unsendable settlements go to the pool pending queue (`poolclient.send_or_spool`).
- Issued tickets are recorded as in flight (`poolflow.record_open`); if the issuing process dies unclosed → `poolflow.reap_orphans` collects them.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any, Callable, Mapping

from . import poolclient as PC
from . import poolflow as PF
from . import poolpick as PP

LOG = logging.getLogger(__name__)

TICKET, WAIT, DOWN, NONE = "ticket", "wait", "down", "none"
#: max times to return and avoid a pool ticket unusable locally / paid when not allowed, and pick again
MAX_REPICK = 3
#: when the pool's recovery time is past / imminent, wait at least this long before asking again (⛔ hammering, one flow per ask)
MIN_WAIT_S = 60
#: pool unreachable / refused: ask again after this long
POOL_RETRY_S = 300
_EFFORT_TAIL = re.compile(r"^(?P<m>.+)-(?P<e>low|medium|high)$")
DEFAULT_EFFORT = "high"


def entry(model: str, effort: str = "") -> str:
    """A tier's (model, effort) → one entry of the pool order `"<model> <effort>"`. agy model names often carry it (`gemini-4-neon-high` → `gemini-4-neon high`)."""
    model, effort = str(model or "").strip(), str(effort or "").strip().lower()
    if not effort:
        m = _EFFORT_TAIL.match(model)
        if m:
            model, effort = m.group("m"), m.group("e")
    return f"{model} {effort or DEFAULT_EFFORT}"


def tier_entries(*purposes: str) -> list[str]:
    """Models per tier (`agy.<purpose>`) in order, deduped into the pool order; unreadable tiers skipped."""
    from .modeltiers import ModelTierError, resolve
    out: list[str] = []
    for p in purposes:
        try:
            t = resolve("agy", p)
        except ModelTierError:
            continue
        if t.model and (e := entry(t.model, t.effort)) not in out:
            out.append(e)
    return out


def inline_orders(site: str, category: str, chain: list[str]) -> dict:
    """Call-site order → inline orders (a path on the pool's host means nothing locally)."""
    return {"version": 1, "sites": {PP.site_key(site, category): {"chain": list(chain), "by": "gideon", "at": "2026-12-06T00:00:00Z"}}}


class AgyTicket:
    """One agy task's flow in the pool: at most one ticket in hand. `start()` picks; quota / auth failures only report to the pool; `ok()` / `release()` finish."""

    def __init__(self, *, site: str, category: str, chain: list[str] | None = None, task_id: str = "", allow_paid: bool = False,
                 now: Callable[[], float] = time.time, flow: Any = None, session_id: str = ""):
        self.site, self.category, self.task_id = site, category, task_id
        self.chain = chain
        self.allow_paid = allow_paid
        self.now = now
        self.flow = flow or PF.Flow()
        self.session_id = session_id
        self.step: PF.Step | None = None
        self.state = NONE
        self.until: float | None = None                  # WAIT / DOWN: earliest next ask (WAIT clamped to at least MIN_WAIT_S)
        self.reset_at: float | None = None               # WAIT: the pool's raw recovery time (for fallback records; None if the pool can't tell)
        self.reasons: dict[str, str] = {}
        self.why = ""
        self.used = False                                # agy ran on this ticket (can't be returned as unused)
        self.skipped: list[str] = []                     # accounts returned as unusable locally (`account id:reason`)

    # ---- read-only view ----
    @property
    def account(self) -> str:
        return self.step.account_id if self.step else ""

    @property
    def ticket(self) -> str:
        return self.step.ticket if self.step else ""

    @property
    def env(self) -> dict[str, str]:
        """Env to add to the child (⛔ holds credentials, not printed / written): empty value = remove the key (login slot removes `GEMINI_API_KEY`, ⛔ pay-per-use billing)."""
        return dict(self.step.env) if self.step else {}

    @property
    def secrets(self) -> list[str]:
        return [v for v in self.env.values() if v]

    @property
    def login(self) -> bool:
        return self.step is not None and not self.secrets

    # ---- picking ----
    def _orders(self) -> dict | None:
        chain = self.chain if self.chain is not None else tier_entries("default")
        return inline_orders(self.site, self.category, chain) if chain else None

    def _unusable(self, step: PF.Step) -> str:
        if not step.usable:
            return step.why or "pool says this slot is unusable on this machine"
        if step.family and step.family != "agy":
            return f"not an agy account ({step.family})"
        if step.tier == "paid" and not step.promoted and not self.allow_paid:
            return "paid key slot not allowed (⛔ pay-per-use)"
        return ""

    def _wait(self, why: str, until: float | None, reasons: Mapping[str, str] | None = None, *, state: str = WAIT) -> None:
        self.step, self.state = None, state
        self.until = None if until is None else float(until)
        self.reasons, self.why = dict(reasons or {"pool": why}), why

    def _down(self, e: Exception) -> None:
        self._wait(f"account pool unavailable ({type(e).__name__}: {str(e)[:120]})", self.now() + POOL_RETRY_S, state=DOWN)

    def start(self) -> bool:
        """Ask the pool for a usable ticket; reuse one in hand. → holding one. No account / pool unreachable → False (see `state` / `until` / `reasons`)."""
        if self.step is not None:
            return True
        if self.state in (WAIT, DOWN) and self.until is not None and self.now() < self.until:
            return False                                   # the pool just said when (or was unreachable, retry later): don't ask before then
        self.step, self.state, self.until, self.reset_at, self.reasons, self.why = None, NONE, None, None, {}, ""
        orders = self._orders()
        if orders is None:
            self._wait("no usable agy model tier (agy.<tier> in config/models.toml)", None, state=DOWN)
            return False
        try:
            PC.flush_spool()
            PF.reap_orphans()
            step = self._vet(self._flow_start(orders, ()), orders)
        except (PC.PoolError, OSError, ValueError) as e:
            self._down(e)
            return False
        return self._take(step)

    def _flow_start(self, orders: dict, avoid: tuple[str, ...]) -> PF.Step:
        return self.flow.start(site=self.site, category=self.category, task_id=self.task_id, orders=orders, avoid=avoid)

    def _vet(self, step: PF.Step, orders: dict, avoid: list[str] | None = None) -> PF.Step:
        """A ticket unusable locally / not allowed → return as failed with 0 cost, avoid it and pick again, at most MAX_REPICK times."""
        avoid = avoid if avoid is not None else []
        for _ in range(MAX_REPICK):
            if step.kind != PF.TICKET or not (why := self._unusable(step)):
                return step
            LOG.info("agy ticket from pool unusable, returning and repicking: %s %s", step.account_id, why)
            self.skipped.append(f"{step.account_id}:{why}")
            self._put_back(step)
            avoid.append(step.account_id or step.account)
            step = self._flow_start(orders, tuple(avoid))
        if step.kind == PF.TICKET and self._unusable(step):
            self._put_back(step)
            return PF.Step(PF.ERROR, flow=step.flow, why="pool kept handing out agy tickets unusable on this machine")
        return step

    def _take(self, step: PF.Step) -> bool:
        if step.kind == PF.TICKET:
            self.step, self.state, self.until, self.reset_at, self.reasons, self.why, self.used = step, TICKET, None, None, {}, "", False
            try:
                PF.record_open(step, session_id=self.session_id)
            except OSError as e:
                LOG.warning("recording owner of in-flight ticket %s failed (pool TTL is the backstop): %s", step.ticket, e)
            return True
        if step.kind == PF.WAIT:
            self._abandon(step.flow)
            until = max(step.until, self.now() + MIN_WAIT_S) if step.until is not None else None
            reasons = dict(step.reasons or {}) or {"pool": "no account at all"}
            self._wait("pool Wait: " + ("; ".join(f"{k}:{v}" for k, v in reasons.items())[:240] or "agy unavailable"), until, reasons)
            self.reset_at = step.until
        else:                                              # no order defined / capped / closed / unreadable reply: this flow is done
            self.flow.reset()
            self._wait(step.why or step.note or "pool gave no ticket", self.now() + POOL_RETRY_S, state=DOWN)
        return False

    def _abandon(self, flow: str) -> None:
        """With no account at all the pool's flow sits waiting: abandon it (best effort)."""
        if flow:
            try:
                PC.flow_report({"flow": flow, "outcome": "abandon"})
            except PC.PoolError as e:
                LOG.info("abandoning pool flow %s failed (harmless, the pool expires it): %s", flow, type(e).__name__)
        self.flow.reset()

    def _put_back(self, step: PF.Step) -> None:
        try:
            PC.send_or_spool("flow_report", {"flow": step.flow, "ticket": step.ticket, "outcome": "failed", "cost_usd": 0})
        except (PC.PoolError, OSError) as e:
            LOG.warning("returning pool ticket %s failed (pool TTL is the backstop): %s", step.ticket, type(e).__name__)
        self.flow.reset()

    # ---- account faults: only report; the pool switches slots ----
    def limited(self, until: float | None = None) -> bool:
        """Quota hit: report to the pool (`until` = structured reset time read; None if unreadable, ⛔ passing a guess as fact). → True = slot switched, new ticket in hand."""
        return self._swap("limited", max(float(until), self.now() + 60) if until is not None else None)

    def auth_failed(self) -> bool:
        return self._swap("auth_failed", None)

    def _swap(self, outcome: str, until: float | None) -> bool:
        old = self.step
        if old is None:
            return False
        orders = self._orders()
        avoid = [old.account_id or old.account]
        self.step, self.state = None, NONE
        evidence = {"family": "agy", "account": old.account_id or old.account, "outcome": outcome, "until": until}
        try:
            step = self.flow.report(outcome, until=until, evidence=evidence)
        except (PC.PoolError, OSError, ValueError) as e:   # report failed: close the old ticket as failed, re-report the fault ticketless via report_outcome (⛔ resending flow_report limited)
            self._settle_failed_swap(old, evidence)
            self._down(e)
            return False
        self._forget(old.ticket)
        try:
            if step.is_ticket and orders is not None:
                step = self._vet(step, orders, avoid)
        except (PC.PoolError, OSError, ValueError) as e:
            self._down(e)
            return False
        return self._take(step)

    def _settle_failed_swap(self, old: PF.Step, evidence: dict) -> None:
        try:
            PC.send_or_spool("flow_report", {"flow": self.flow.flow, "ticket": old.ticket, "outcome": "failed",
                                             "cost_usd": None if self.used else 0})
        except (PC.PoolError, OSError) as e:
            LOG.warning("closing old ticket %s failed (pool TTL is the backstop): %s", old.ticket, type(e).__name__)
        if not self.flow.outcome_deferred:                  # pool answered after timeout but can't tell if the report applied: re-report is already in the reap row
            try:
                PC.send_or_spool("report_outcome", {k: v for k, v in evidence.items() if v is not None})
            except (PC.PoolError, OSError) as e:
                LOG.warning("re-reporting \"%s %s\" to the pool failed (it may pick it again): %s", evidence.get("account"), evidence.get("outcome"), type(e).__name__)
        self._forget(old.ticket)
        self.flow.reset()

    def _forget(self, ticket: str) -> None:
        try:
            PF.forget(ticket)
        except OSError as e:                                # an undeletable in-flight record is just an extra row (orphan reaping rechecks), ⛔ losing the answer we have
            LOG.warning("deleting in-flight record %s failed: %s", ticket, e)

    # ---- finishing ----
    def _close(self, outcome: str, *, cost: float | None) -> None:
        old = self.step
        if old is None:
            return
        self.step, self.state = None, NONE
        args: dict[str, Any] = {"flow": self.flow.flow, "ticket": old.ticket, "outcome": outcome, "cost_usd": cost}
        try:
            sent = PC.send_or_spool("flow_report", args)
        except (PC.PoolError, OSError) as e:                # pool refused / pending queue unwritable: keep the row; reap_orphans collects after this process exits
            LOG.warning("settling pool ticket %s (%s) failed (%s), left for orphan reaping", old.ticket, outcome, type(e).__name__)
            self.flow.reset()
            return
        self._forget(old.ticket)
        if not sent.get("sent"):
            LOG.info("pool not reachable; settlement of ticket %s (%s) queued for resend", old.ticket, outcome)
        self.flow.reset()

    def ok(self) -> None:
        """The task succeeded: finish as `ok`."""
        self._close("ok", cost=None)

    def release(self) -> None:
        """Finish without success: agy never started = `failed` with 0 cost (not the account's fault); started = `failed` (no cost reported)."""
        self._close("failed", cost=None if self.used else 0)
