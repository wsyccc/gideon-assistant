# -*- coding: utf-8 -*-
"""The executor's generic write graph (design: docs/design/executor-writeflow.md).

Every kind=write capability goes through the same LangGraph graph via `Executor` (only via `adapters/flowgraph.py`); newly registered ones automatically:

    prepare → effect (handler, once) → readback (verify) → settle → [notify]
                                           ↑   │ readback itself fails
                                           └ wait (interrupt in PG checkpoint, tick resumes when due) / park (stop now, tick continues)

Three readback results (verify's contract, see `NOT_EFFECTIVE` / `ReadbackError`):
- `(True, evidence)` → succeeded;
- `(NOT_EFFECTIVE, evidence)` = read, definitely didn't take effect → failed (⛔ retry);
- raises (`ReadbackError` or any exception: secrets / IMAP / network / timeout) = readback itself failed → back to the readback node with backoff
  (gaps 1, 5, 10, 15, 20… min, cumulated from execution up to the capability's readback window, default 60 min); still unreadable then → unknown;
- anything else (`False` / `None`, old style) = read but can't tell → unknown (⛔ retry, as before).
There is **no** edge from readback back to execution; the effect node marks the receipt effect first, so a re-entry after a crash only reads back / unknown, ⛔ rerunning the handler.

Retry on failure before writing (`core/writeretry.py`): the handler raises `RetryableBeforeEffectError` (temporary failure with certainly nothing written: calendar read / dedup timeout,
handshake timeout, can't connect, 5xx) and the registry has this capability + kind → not failed; the whole thing is requeued at 1/5/10/15/20 min, at most 5 times
(`effect → requeue_wait/park → effect`, waiting as for readback: PG checkpoint interrupt / park for tick); a successful redo is read back as usual;
all 5 fail → failed (nothing written). The only edge back to effect, taken only for failures where the handler had no side effect;
unknown outcomes (the request may have reached the other side) stay unknown, ⛔ redone.

The synchronous part (prepare → effect → first readback) doesn't touch PG; only a failed readback that must wait hands the thread to the PG checkpoint
(thread_id = `executor:<request_id>`, `hand_over`); `bin/gideon readback tick` (every 2 min on server) resumes when due;
no tick registered here / PG unreachable → unknown right away (with `readback recheck` to judge later), ⛔ pretending it will recheck.
Graph state holds only flow fields (⛔ params / results / evidence: those are in the local receipt, so keys never enter checkpoints).
"""
from __future__ import annotations

import fcntl
import hashlib
import re
import tomllib
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, TypedDict

from ..config import Capability, resolve_handler
from ..timeutil import home_tz
from . import writeretry as WR
from .store import FAILED, RUNNING, SUCCEEDED, UNKNOWN, Receipt, Store

FLOW = "executor"
DEFAULT_WINDOW_MIN = 60          # at most 1 hour cumulated from execution
FIRST_GAP_MIN, GAP_STEP_MIN = 1, 5   # gaps 1, 5, 10, 15, 20… min (nth wait = 5·(n-1), first is 1 min)
STUCK_READBACK = timedelta(minutes=10)   # sitting in readback this long = crashed inside it; tick continues
ROOT = Path(__file__).resolve().parents[3]
TICK_CMD = "bin/gideon readback tick"
NOTIFY_CAP = "notify.owner_push"


class _LazyFG:
    """langgraph is imported only when the write graph really runs (0.2s+; many entries import the executor)."""

    def __getattr__(self, name):
        from ..adapters import flowgraph
        return getattr(flowgraph, name)


FG: Any = _LazyFG()


def pg_checkpointer(flow: str):
    """Default checkpoint = NAS PG (`flowgraph.pg_checkpointer`); lazy import."""
    return FG.pg_checkpointer(flow)


class ReadbackError(RuntimeError):
    """verify's readback itself failed (secrets / IMAP / network / timeout / remote not yet persisted): read again with backoff, ⛔ judge as not effective."""


class _NotEffective:
    def __repr__(self) -> str:
        return "NOT_EFFECTIVE"


#: verify returning `(NOT_EFFECTIVE, evidence)` = read, definitely not effective → failed (no retry)
NOT_EFFECTIVE: Any = _NotEffective()


class State(TypedDict, total=False):
    """Flow fields only (they go into the PG checkpoint); params / results / evidence are in the local receipt."""
    request_id: str
    capability: str
    mode: str            # run (executor, synchronous) / tick (read again when due) / recheck (one later re-judgement)
    durable: bool        # has checkpoint: a failed readback can interrupt and wait; else → park (receipt says wait, tick takes it)
    verdict: str         # previous step's conclusion (routing reads it)
    outcome: str         # succeeded / failed / unknown / waiting
    error: str
    attempts: int        # failed readbacks
    retry: bool          # waiting for a failed-before-write retry (when due go back to effect, not readback)
    settled: bool        # this run really closed the receipt (if someone else did, ⛔ notify again)


def gap_minutes(n: int) -> int:
    """Wait after the nth failed readback (n ≥ 1): 1, 5, 10, 15, 20…"""
    return FIRST_GAP_MIN if n <= 1 else GAP_STEP_MIN * (n - 1)


def offset_minutes(attempts: int) -> int:
    """After `attempts` failures, minutes from execution to the next readback (cumulated): 1, 6, 16, 31, 51, 76…"""
    return sum(gap_minutes(i) for i in range(1, attempts + 1))


def window_minutes(cap: Capability) -> int:
    w = getattr(cap, "readback_window_min", None)
    return DEFAULT_WINDOW_MIN if w is None else int(w)


def next_at(effect_at: datetime, deadline: datetime, attempts: int) -> datetime:
    """Next readback time: cumulated backoff, capped at the deadline (one last read at the deadline)."""
    return min(effect_at + timedelta(minutes=offset_minutes(attempts)), deadline)


def thread_biz(request_id: str) -> str:
    """Business id for thread_id: request_id itself if valid (executor:<request_id>), else a hash (has ':' / too long)."""
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,127}", request_id or ""):
        return request_id
    return "h-" + hashlib.sha256((request_id or "").encode()).hexdigest()[:40]


def _iso(d: datetime) -> str:
    return d.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse(iso: str | None) -> datetime | None:
    if not iso:
        return None
    d = datetime.fromisoformat(iso)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _hm(iso: str | None) -> str:
    d = _parse(iso)
    return d.astimezone(home_tz()).strftime("%H:%M") if d else "?"


# ---------------------------------------------------------------- graph

@dataclass
class WriteFlow:
    """Nodes of one write request (bound to this capability / params / ctx); the graph shape is the same for all write capabilities."""
    cap: Capability
    params: dict
    ctx: Any                                   # executor.Context
    store: Store
    now: Callable[[], datetime]
    notify: Callable[[Capability, Receipt, str], str] | None = None
    effects: list = field(default_factory=list)   # handler calls in this process (tests lock "only once")
    params_ok: bool = True                        # params re-normalize under the current registry (tick / recheck; False = the receipt's old params)

    @property
    def rid(self) -> str:
        return self.ctx.request_id

    def _rec(self) -> Receipt:
        rec = self.store.get(self.rid)
        if rec is None:
            raise FG.FlowError(f"receipt {self.rid} is gone")
        return rec

    # ---- nodes ----
    def prepare(self, state: State) -> dict:
        """run: continue only if handler / verify load (else nothing was done); tick / recheck: is the receipt still waiting?"""
        if state.get("mode") == "run":
            rec = self._rec()
            if rec.status != RUNNING:         # closed by recover while waiting for the capability lock: ⛔ call the handler again
                return {"verdict": "already", "outcome": rec.status, "error": rec.error}
            try:
                resolve_handler(self.cap.handler)
                resolve_handler(self.cap.verify)
            except Exception as e:  # broad on purpose — can't load = nothing done
                return {"verdict": "no_handler", "outcome": FAILED, "error": f"handler failed to load: {e}"}
            self.store.set_flow(self.rid, phase="prepare", attempts=0)
            return {"verdict": "fresh", "attempts": 0}
        rec = self._rec()
        if state.get("mode") == "recheck":
            ok = rec.status == UNKNOWN and rec.result is not None
            return {"verdict": "recheck" if ok else "already", "attempts": rec.attempts}
        if rec.status != RUNNING or rec.phase not in ("wait", "readback", "handover", "retry", "rhandover"):
            return {"verdict": "already", "attempts": rec.attempts}
        due = rec.phase == "readback" or (_parse(rec.next_at) or self.now()) <= self.now()
        return {"verdict": "due" if due else "not_due", "attempts": rec.attempts, "retry": rec.phase in ("retry", "rhandover")}

    def effect(self, state: State) -> dict:
        """Mark effect (+ deadline) before calling the handler; persist its result before reading back.
        Entered only from prepare (first time) or retry (requeued failed-before-write): any other phase = node re-entry, ⛔ call again."""
        from .executor import BeforeEffectError, RetryableBeforeEffectError
        rec = self._rec()
        if rec.phase not in ("prepare", "retry", "rhandover"):     # node re-entry: ⛔ call the handler again
            if rec.status == RUNNING and rec.phase in ("readback", "wait", "handover") and rec.result is not None:
                # the redo wrote and the receipt reached readback, but the process died before committing this node's checkpoint: result is saved, go read back (don't close as unknown)
                return {"verdict": "returned", "attempts": 0}
            return {"verdict": "effect_error", "outcome": UNKNOWN, "error": "process interrupted during execution, result unconfirmed"}      # died inside the handler: unknown
        at = self.now()
        self.store.set_flow(self.rid, phase="effect", effect_at=_iso(at),
                            deadline_at=_iso(at + timedelta(minutes=window_minutes(self.cap))))
        self.effects.append(self.rid)
        try:
            result = resolve_handler(self.cap.handler)(self.params, self.ctx)
        except RetryableBeforeEffectError as e:
            return self._requeue_or_fail(rec, e)
        except BeforeEffectError as e:
            return {"verdict": "before_effect", "outcome": FAILED, "error": str(e)}
        except Exception as e:  # broad on purpose — the side effect may have happened
            return {"verdict": "effect_error", "outcome": UNKNOWN, "error": f"{type(e).__name__}: {e}"}
        self.store.save_result(self.rid, result)
        self.store.set_flow(self.rid, phase="readback")
        return {"verdict": "returned", "attempts": 0}

    def _requeue_or_fail(self, rec: Receipt, e: Any) -> dict:
        """Temporary failure before writing: registered + attempts left → requeue; else failed like BeforeEffectError (nothing written)."""
        n = rec.retries + 1
        if e.kind == "write_5xx" and self.rid.startswith(WR.NO_QUEUE_PREFIXES):
            return {"verdict": "effect_error", "outcome": UNKNOWN,    # 5xx doesn't mean not accepted: ⛔ record failed (the card could be clicked again = written twice)
                    "error": f"write request got 5xx, unsure whether it was accepted: ⛔ check the calendar first; {e}"[:600]}
        if not WR.allowed(self.cap.id, e.kind, self.rid):
            return {"verdict": "before_effect", "outcome": FAILED, "error": str(e)}
        if n > WR.MAX_RETRIES and e.kind == "write_5xx":     # iCloud 5xx doesn't mean not accepted (may have committed, gateway then 502 / 504): can't say "not written"
            return {"verdict": "effect_error", "outcome": UNKNOWN,
                    "error": f"iCloud answered the write with 5xx {n} times in a row, unsure whether it was accepted: ⛔ check the calendar before redoing; last: {e}"[:600]}
        if n > WR.MAX_RETRIES:
            return {"verdict": "before_effect", "outcome": FAILED,
                    "error": f"kept failing before the write: retried {rec.retries} times at {'/'.join(map(str, WR.GAPS_MIN))} min ({n} attempts) and still not written, "
                             f"nothing was written; last ({WR.KINDS.get(e.kind, e.kind)}): {e}"[:600]}
        self.store.set_flow(self.rid, retries=n, effect_at=_iso(self.now()))      # failure time = start of the next retry's wait
        return {"verdict": "requeue", "error": f"failed before writing (attempt {n}, {WR.KINDS.get(e.kind, e.kind)}): {e}"[:300]}

    def readback(self, state: State) -> dict:
        """Call verify once; three results: effective / read as not effective / can't tell; a failing readback is counted and routing decides wait or close."""
        rec = self._rec()
        if state.get("mode") != "recheck":
            self.store.set_flow(self.rid, phase="readback")
        try:
            ok, evidence = resolve_handler(self.cap.verify)(self.params, rec.result, self.ctx)
        except Exception as e:  # broad on purpose — readback itself failed (secrets / IMAP / network / timeout / code bug)
            n = max(int(state.get("attempts") or 0), rec.attempts) + 1   # the receipt wins (reads without checkpoint while PG was down make the thread's count stale)
            if state.get("mode") != "recheck":
                self.store.set_flow(self.rid, attempts=n)
            deadline = _parse(rec.deadline_at) or self.now()
            gave_up = state.get("mode") == "recheck" or self.now() >= deadline
            return {"verdict": "gave_up" if gave_up else "error", "attempts": n,
                    "outcome": UNKNOWN if gave_up else "waiting", "error": f"readback error: {type(e).__name__}: {e}"[:300]}
        self.store.save_verify(self.rid, evidence)
        if ok is True:
            return {"verdict": "ok", "outcome": SUCCEEDED, "error": ""}
        if ok is NOT_EFFECTIVE:
            return {"verdict": "not_effective", "outcome": FAILED, "error": "readback shows it did not take effect"}
        return {"verdict": "undetermined", "outcome": UNKNOWN, "error": "read-back did not confirm the effect"}

    def _schedule(self, state: State, phase: str = "wait") -> str:
        rec = self._rec()
        eff = _parse(rec.effect_at) or self.now()
        n = max(int(state.get("attempts") or 0), rec.attempts)
        nxt = _iso(next_at(eff, _parse(rec.deadline_at) or eff, n))
        self.store.set_flow(self.rid, phase=phase, next_at=nxt)
        return nxt

    def wait(self, state: State) -> dict:
        """Record the next readback time and interrupt in the PG checkpoint; tick resumes back to readback (re-entry computes the same time)."""
        nxt = self._schedule(state)
        FG.interrupt({"request_id": self.rid, "next_at": nxt})
        return {"verdict": "resumed"}

    def park(self, state: State) -> dict:
        """No checkpoint: the sync part marks handover (executor is handing it to the PG thread, tick ⛔ grabs it); a tick without PG marks wait for the next round."""
        self._schedule(state, "handover" if state.get("mode") == "run" else "wait")
        return {"outcome": "waiting"}

    def _schedule_retry(self, phase: str) -> str:
        """Next redo time for failed-before-write = failure time + nth gap (1/5/10/15/20 min; same on re-entry)."""
        rec = self._rec()
        base = _parse(rec.effect_at) or self.now()
        nxt = _iso(base + timedelta(minutes=WR.gap_for(max(1, min(rec.retries, WR.MAX_RETRIES)))))
        self.store.set_flow(self.rid, phase=phase, next_at=nxt)
        return nxt

    def requeue_wait(self, state: State) -> dict:
        """Failed before writing, waiting to redo: record time and interrupt in the PG checkpoint; tick resumes back to effect.
        On node re-entry (resume reruns the node) check the receipt first: not "just failed / queued" (effect / retry / rhandover) = stale thread
        (e.g. during a PG outage tick already redid and wrote without checkpoint, then the old thread resumes) → end doing nothing, ⛔ set back to retry and write twice."""
        rec = self._rec()
        if rec.status != RUNNING or rec.phase not in ("effect", "retry", "rhandover"):
            return {"verdict": "stale"}
        nxt = self._schedule_retry("retry")
        FG.interrupt({"request_id": self.rid, "next_at": nxt, "retry": True})
        return {"verdict": "resumed"}

    @staticmethod
    def after_requeue(state: State) -> str:
        return "stale" if state.get("verdict") == "stale" else "go"

    def requeue_park(self, state: State) -> dict:
        """No checkpoint: the sync part marks rhandover (executor is handing it to the PG thread, tick ⛔ grabs it); a tick without PG marks retry for the next round."""
        self._schedule_retry("rhandover" if state.get("mode") == "run" else "retry")
        return {"outcome": "waiting"}

    def settle(self, state: State) -> dict:
        """Close the receipt per the verdict (running → final; recheck only changes unknown ones)."""
        rec, outcome, err = self._rec(), state.get("outcome") or UNKNOWN, state.get("error") or ""
        if state.get("mode") == "recheck":
            if outcome == UNKNOWN:            # still unreadable: keep the original execution / readback reason
                err = f"{rec.error} | recheck still can't read back: {err}"[:600]
            after = self.store.regrade(self.rid, outcome, verify=rec.verify, error=err)
            return {"outcome": outcome, "settled": after.status == outcome}
        if rec.status != RUNNING:             # another process closed it: ⛔ overwrite, ⛔ notify again
            return {"outcome": rec.status, "settled": False}
        after = self.store.finish(self.rid, outcome, result=rec.result, verify=rec.verify, error=err, only_running=True)
        self.store.set_flow(self.rid, phase="done")
        return {"outcome": outcome, "settled": after.status == outcome}

    def tell(self, state: State) -> dict:
        """Delayed conclusion (closed by tick): tell Alex in the original topic; a failed push is only noted, ⛔ affects the receipt."""
        if self.notify is None or self.cap.id == NOTIFY_CAP:     # ⛔ push again for the push's own readback (would chain)
            return {}
        try:
            return {"error": (state.get("error") or "") + f" | notify: {self.notify(self.cap, self._rec(), state['outcome'])}"}
        except Exception as e:  # broad on purpose — a failed notification doesn't change the write's verdict
            return {"error": (state.get("error") or "") + f" | notify failed: {type(e).__name__}"}

    # ---- routing ----
    @staticmethod
    def after_prepare(state: State) -> str:
        v = state.get("verdict")
        if v == "no_handler":
            return "no_handler"
        if v == "already":
            return "already"
        if state.get("mode") == "run":
            return "fresh"
        if state.get("retry"):  # waiting to redo a failed-before-write: when due (or a checkpoint-less tick, which picks due ones) go to effect
            return "retry_not_due" if v == "not_due" and state.get("durable") else "retry_due"
        if v == "not_due" and state.get("durable"):
            return "not_due"
        return "due"            # recheck / due / checkpoint-less tick (tick picks due ones)

    @staticmethod
    def after_effect(state: State) -> str:
        v = state.get("verdict")
        if v == "requeue":
            return "requeue_wait" if state.get("durable") else "requeue_park"
        return "returned" if v == "returned" else v or "effect_error"

    @staticmethod
    def after_readback(state: State) -> str:
        v = state.get("verdict")
        if v == "error":
            return "retry_wait" if state.get("durable") else "retry_park"
        return v or "undetermined"

    @staticmethod
    def after_settle(state: State) -> str:
        return "tell" if state.get("mode") == "tick" and state.get("settled") else "quiet"

    def build(self, checkpointer: Any = None) -> Any:
        return FG.build(State, {"prepare": self.prepare, "effect": self.effect, "readback": self.readback,
                                "wait": self.wait, "park": self.park, "settle": self.settle, "tell": self.tell,
                                "requeue_wait": self.requeue_wait, "requeue_park": self.requeue_park},
                        entry="prepare",
                        edges=[("wait", "readback"), ("park", FG.END), ("tell", FG.END), ("requeue_park", FG.END)],
                        branches={
                            "prepare": (self.after_prepare, {"no_handler": "settle", "already": FG.END,
                                                             "fresh": "effect", "due": "readback", "not_due": "wait",
                                                             "retry_due": "effect", "retry_not_due": "requeue_wait"}),
                            "effect": (self.after_effect, {"returned": "readback", "before_effect": "settle",
                                                           "effect_error": "settle", "requeue_wait": "requeue_wait",
                                                           "requeue_park": "requeue_park"}),
                            "readback": (self.after_readback, {"ok": "settle", "not_effective": "settle",
                                                               "undetermined": "settle", "gave_up": "settle",
                                                               "retry_wait": "wait", "retry_park": "park"}),
                            "settle": (self.after_settle, {"tell": "tell", "quiet": FG.END}),
                            "requeue_wait": (self.after_requeue, {"go": "effect", "stale": FG.END}),
                        },
                        checkpointer=checkpointer, name=FLOW)


# ---------------------------------------------------------------- executor's sync part / hand to PG / tick / recheck

def tick_hosts(root: Path = ROOT) -> set[str]:
    """Machines with the `readback tick` job registered (only their write operations can wait and read back later)."""
    try:
        raw = tomllib.loads((root / "config" / "services.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return set()
    return {str(s.get("host")) for s in raw.get("service", []) if str(s.get("command", "")).startswith(TICK_CMD)}


def run_write(ex: Any, cap: Capability, params: dict, ctx: Any) -> tuple[str, str, bool]:
    """The executor's sync part: run the graph without checkpoint; stopped at park (readback failed, must wait) → hand to a PG thread. → (status, text for caller, waiting for later readback?).
    While waiting it's still unknown to callers (same contract: unknown = may have taken effect, ⛔ rerun); pending=True + the text says it will be rechecked."""
    flow = WriteFlow(cap, params, ctx, ex.store, ex.now)
    if ctx.origin:
        ex.store.set_flow(ctx.request_id, origin_json=_json(ctx.origin))
    try:
        final = flow.build().invoke({"request_id": ctx.request_id, "capability": cap.id, "mode": "run", "durable": False})
    except Exception as e:  # broad on purpose — the graph itself failed (receipt DB unwritable…): close by how far it got
        rec = ex.store.get(ctx.request_id)
        st = FAILED if rec is None or rec.phase in (None, "prepare") else UNKNOWN
        ex.store.finish(ctx.request_id, st, result=rec.result if rec else None, error=f"write graph error: {type(e).__name__}: {e}",
                        only_running=True)
        return st, f"write graph error: {e}" + ("" if st == FAILED else " -- the side effect may have happened, ⛔ don't rerun"), False
    outcome = final.get("outcome") or UNKNOWN
    if outcome != "waiting":
        return outcome, _sync_message(outcome, final.get("error") or ""), False
    err = final.get("error") or ""
    rec0 = ex.store.get(ctx.request_id)
    requeue = rec0 is not None and rec0.phase == "rhandover"       # failed before writing and queued to redo (no side effect), not a readback error
    why = _cannot_wait(ex) or _hand_over(ex, flow, cap, ctx.request_id)
    rec = ex.store.get(ctx.request_id)
    if rec is not None and rec.status != RUNNING:          # already read and closed during handover (due immediately)
        return rec.status, _sync_message(rec.status, rec.error), False
    # the receipt may have moved on during handover (slower than the first backoff: tick / the handover thread redid, wrote and reached readback): trust the current receipt, don't record a written one as "not written"
    queued = requeue and rec is not None and rec.phase in ("rhandover", "retry") and rec.result is None
    if why is None:
        return UNKNOWN, (retry_message(rec, err) if queued else pending_message(rec, err)), True
    if queued:                                             # can't queue retries here: nothing written, record failed (same as without retry)
        ex.store.finish(ctx.request_id, FAILED, error=f"{err}; {why}, can't queue a retry", only_running=True)
        ex.store.set_flow(ctx.request_id, phase="done")
        rec = ex.store.get(ctx.request_id)
        return (rec.status if rec else FAILED), f"{err}; {why}, can't retry automatically. Nothing was written", False
    rec = ex.store.finish(ctx.request_id, UNKNOWN, result=rec.result if rec else None, verify=rec.verify if rec else None,
                          error=f"{err}; {why}, can't queue a later readback", only_running=True)
    if rec is not None and rec.status != UNKNOWN:
        return rec.status, _sync_message(rec.status, rec.error), False
    ex.store.set_flow(ctx.request_id, phase="done")
    return UNKNOWN, (f"executed, but readback failed ({err[:160]}); {why}, can't recheck automatically. ⛔ don't resend; "
                     f"judge it later with: bin/gideon readback recheck {ctx.request_id}"), False


def pending_message(rec: Receipt | None, err: str = "") -> str:
    """Text for the caller while waiting for a later readback (⛔ suggesting a resend)."""
    nxt, dl = (_hm(rec.next_at), _hm(rec.deadline_at)) if rec else ("?", "?")
    why = f"({err[:160]})" if err else ""
    return f"executed (handed off), but readback isn't available yet{why}. It will be rechecked: next {nxt}, verdict by {dl}, reported to this topic. ⛔ don't resend"


def retry_message(rec: Receipt | None, err: str = "") -> str:
    """Text for the caller when a failed-before-write is queued for retry (⛔ suggesting a resend / "create it later": it is already queued)."""
    nxt = _hm(rec.next_at) if rec else "?"
    n = rec.retries if rec else 1
    gaps = "/".join(map(str, WR.GAPS_MIN))
    return (f"not written, and nothing was written (failed before writing: {(err or rec.error if rec else err)[:160]}). Queued for automatic retry: retry {n} at {nxt}, "
            f"then at {gaps} min gaps, at most {WR.MAX_RETRIES} retries; success (with readback time) or {WR.MAX_RETRIES} failures (saying where it's stuck) "
            f"will be reported to this topic. ⛔ don't resend, ⛔ don't just say \"create it later\"")


def _hand_over(ex: Any, flow: WriteFlow, cap: Capability, rid: str) -> str | None:
    """Hand to PG thread `executor:<rid>` (prepare → interrupt in wait). → None = handed over (or tick already took it); else why not."""
    try:
        with ex.checkpointer(FLOW) as cp:
            r = FG.run_thread(flow.build(cp), FLOW, thread_biz(rid),
                              {"request_id": rid, "capability": cap.id, "mode": "tick", "durable": True})
    except Exception as e:  # broad on purpose — can't hand over (PG down / lock)
        if "is running elsewhere" in str(e):           # thread busy (hash clash / anomaly): tick continues it as wait / retry, ⛔ stuck in handover unattended
            cur = ex.store.get(rid)
            ex.store.set_flow(rid, phase="retry" if cur is not None and cur.phase == "rhandover" else "wait")   # don't treat a queued retry as a readback
            return None
        return f"checkpoint DB unreachable ({type(e).__name__}: {str(e)[:120]})"
    if r.status == "interrupted":
        return None
    rec = ex.store.get(rid)
    return None if rec is not None and rec.status != RUNNING else f"checkpoint thread did not stop at waiting ({r.status})"


def _sync_message(outcome: str, err: str) -> str:
    if outcome == SUCCEEDED:
        return ""
    if outcome == FAILED:
        return err
    return f"{err or 'read-back did not confirm the effect'} -- executed but read-back unconfirmed, ⛔ don't rerun"


def _cannot_wait(ex: Any) -> str | None:
    """Can this machine "wait and read back later": the executor's explicit can_wait wins; else is tick registered here."""
    if ex.can_wait is not None:
        return None if ex.can_wait else "no readback tick registered on this machine"
    try:
        from ..hostid import host_id
        here = ex.host or host_id()
    except Exception:  # broad on purpose — can't identify the machine = don't know whether there's a tick
        return "this machine can't be identified"
    return None if here in tick_hosts() else f"{here} has no readback tick registered"


def _json(obj) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False, default=str)


@contextmanager
def _tick_lock(lock_dir: Path):
    lock_dir.mkdir(parents=True, exist_ok=True)
    with (lock_dir / "readback-tick.lock").open("w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def flow_for(ex: Any, rec: Receipt) -> WriteFlow | None:
    """Receipt → this run's nodes (tick / recheck): params re-normalized per registry (same as at execution), ctx from the receipt's identity and topic."""
    from .executor import Context
    from .params import normalize
    cap = ex.reg.capability(rec.capability)
    if cap is None or cap.kind != "write" or not cap.verify:
        return None
    now = ex.now().astimezone(home_tz())
    params, prob = normalize(cap, dict(rec.params), today=now.date(), tz=home_tz())
    ctx = Context(registry=ex.reg, actor=rec.actor, principal=rec.principal, request_id=rec.request_id, run=ex.run,
                  now=ex.now, store=ex.store, origin=rec.origin)
    return WriteFlow(cap, dict(rec.params) if prob else params, ctx, ex.store, ex.now, notify=ex.notify, params_ok=not prob)


def tick(ex: Any, *, limit: int = 50) -> dict:
    """Continue due readbacks one by one: PG thread waiting → resume; no thread / unfinished → run_thread; PG unreachable → one run without checkpoint.
    One tick at a time (file lock); an error is logged and the next one handled."""
    out: dict = {"resumed": [], "fresh": [], "nodurable": [], "skipped": [], "errors": {}, "recovered": 0}
    with _tick_lock(ex.lock_dir) as got:
        if not got:
            out["busy"] = True
            return out
        out["recovered"] = ex.recover()
        now = ex.now()
        due = ex.store.waiting(now_iso=_iso(now), stuck_before_iso=_iso(now - STUCK_READBACK))[:limit]
        if not due:
            return out
        with ExitStack() as stack:
            try:
                cp = stack.enter_context(ex.checkpointer(FLOW))
            except Exception as e:  # broad on purpose — PG unreachable: read without checkpoint this round
                cp, out["pg_error"] = None, f"{type(e).__name__}: {str(e)[:160]}"
            for rec in due:
                try:
                    _tick_one(ex, rec, cp, out)
                except Exception as e:  # broad on purpose — one failure ⛔ sinks the round
                    out["errors"][rec.request_id] = f"{type(e).__name__}: {str(e)[:200]}"
    return out


def _tick_one(ex: Any, rec: Receipt, cp: Any, out: dict) -> None:
    flow = flow_for(ex, rec)
    if flow is None:
        ex.store.finish(rec.request_id, UNKNOWN, result=rec.result, error="capability no longer registered / not a write capability, can't read back")
        ex.store.set_flow(rec.request_id, phase="done")
        out["skipped"].append(rec.request_id)
        return
    state = {"request_id": rec.request_id, "capability": rec.capability, "mode": "tick", "durable": cp is not None}
    if rec.phase == "retry":              # a redo really calls the handler: check the capability can still run and hold its lock, as the first time
        why = _not_runnable(ex, flow.cap) or _not_allowed(ex, rec, flow)
        if why:
            ex.store.finish(rec.request_id, FAILED, error=f"queued for retry after failing before the write; when due, {why}, not redone (nothing written)", only_running=True)
            ex.store.set_flow(rec.request_id, phase="done")
            out["skipped"].append(rec.request_id)
            after = ex.store.get(rec.request_id)
            if after is not None and after.status == FAILED and ex.notify is not None:
                try:
                    ex.notify(flow.cap, after, FAILED)
                except Exception:  # broad on purpose — a failed notification ⛔ changes the write's verdict
                    pass
            return
        with ex._lock(rec.capability):
            _tick_run(ex, rec, flow, cp, state, out)
        return
    _tick_run(ex, rec, flow, cp, state, out)


def _not_runnable(ex: Any, cap: Capability) -> str | None:
    """When a queued redo is due, can the capability still run here (same first gates as `Executor.execute`: status / runs_on)? → None = yes; else why."""
    if cap.status == "proposed":
        return f"{cap.id} is back to proposed"
    if cap.status == "disabled" and not ex.allow_disabled:
        return f"{cap.id} is disabled"
    if cap.runs_on and not ex.allow_any_host:
        try:
            from ..hostid import host_id
            here = ex.host or host_id()
        except Exception:  # broad on purpose — can't identify the machine = don't redo
            return "this machine can't be identified"
        if here not in cap.runs_on:
            return f"{cap.id} doesn't have this machine ({here}) in runs_on"
    return None


def _not_allowed(ex: Any, rec: Receipt, flow: WriteFlow) -> str | None:
    """When a queued redo is due: is the requester still recognized and do params still validate (identity / params gates of `Executor.execute`)? → None = ok; else why."""
    from . import identity
    kind, _, pid = (rec.principal or "").partition(":")
    try:
        identity.actor_for_principal(ex.reg, kind, pid)
    except identity.IdentityError as e:
        return f"the requester's identity is no longer recognized ({e})"
    if not flow.params_ok:
        return "params fail validation under the current registry"
    return None


def _tick_run(ex: Any, rec: Receipt, flow: WriteFlow, cp: Any, state: dict, out: dict) -> None:
    if cp is None:
        flow.build().invoke(state)
        out["nodurable"].append(rec.request_id)
        return
    biz = thread_biz(rec.request_id)
    app = flow.build(cp)
    snap = app.get_state(FG.thread_config(FLOW, biz))      # judge by the checkpoint snapshot (the registry may not have been updated)
    if snap.created_at is not None and snap.interrupts:
        FG.run_thread(app, FLOW, biz, resume=_iso(ex.now()))
        out["resumed"].append(rec.request_id)
        return
    if snap.created_at is None or snap.next:              # no thread / stopped halfway (crashed in readback): start / continue
        r = FG.run_thread(app, FLOW, biz, state)
        if r.ran:
            out["fresh"].append(rec.request_id)
            return
    flow.build().invoke({**state, "durable": False})       # thread finished / pruned yet receipt still open: read once without checkpoint
    out["nodurable"].append(rec.request_id)


def recheck(ex: Any, request_id: str) -> tuple[str, str]:
    """Re-judge one unknown receipt later: read back once (⛔ rerun handler, ⛔ wait); effective → succeeded, read as not → failed."""
    rec = ex.store.get(request_id)
    if rec is None:
        return "rejected", f"no receipt {request_id}"
    if rec.status != UNKNOWN or rec.result is None:
        return "rejected", f"{request_id} is {rec.status}" + (" (no execution result, nothing to read back against)" if rec.result is None else "") \
            + ": only unknown ones with a result are rechecked"
    flow = flow_for(ex, rec)
    if flow is None:
        return "rejected", f"{rec.capability} is not registered / not a write capability"
    with _tick_lock(ex.lock_dir) as got:             # same lock as tick: ⛔ reading the same batch at once
        if not got:
            return "busy", "readback tick is running; recheck in a minute"
        final = flow.build().invoke({"request_id": request_id, "capability": rec.capability, "mode": "recheck",
                                     "durable": False, "attempts": rec.attempts})
    after = ex.store.get(request_id)
    return (after.status if after else UNKNOWN), final.get("error") or ""


# ---------------------------------------------------------------- telling Alex (Chinese by design: push text the family reads)

def short_title(cap: Capability) -> str:
    return re.split(r"[((]", cap.title, maxsplit=1)[0].strip() or cap.id


def compose(cap: Capability, rec: Receipt, outcome: str) -> tuple[str, str] | None:
    """How to word a delayed conclusion (⛔ suggesting a resend). A success without a source topic isn't pushed (the caller already heard "checking")."""
    name = short_title(cap)
    done = getattr(cap, "done_phrase", "") or "已办好"
    hint = getattr(cap, "check_hint", "") or "到对应的 App / 网页里看一眼"
    if outcome == SUCCEEDED:
        if not rec.origin:
            return None
        if rec.retries:      # written by a retry after failing before the write: include readback time / content as is
            return (f"{name}:{done}",
                    f"「{name}」{done} —— 先前写入前失败(没有写入),第 {rec.retries} 次重试写上并读回核到了:{_readback_text(rec.verify)}。收据 {rec.request_id}")
        return f"{name}:{done}", f"「{name}」{done} —— 读回核到了(先前读回暂时读不到,第 {rec.attempts + 1} 次核到)。收据 {rec.request_id}"
    if outcome == FAILED and rec.retries and rec.result is None:       # kept failing before the write, retries used up: nothing written
        return (f"{name}:一直没写上",
                f"「{name}」写入前一直失败,已按 {'/'.join(map(str, WR.GAPS_MIN))} 分钟重试 {rec.retries} 次,都没写上;"
                f"没有写入任何东西(日历里没有半截数据)。卡在:{(rec.error or '')[:240]}。需要的话稍后再说一遍。收据 {rec.request_id}")
    if outcome == FAILED:
        return f"{name}:核到没生效", f"「{name}」读回核到没生效:{_brief(rec.verify)}。收据 {rec.request_id}"
    return (f"{name}:已交出、没核到",
            f"「{name}」已交出,但到 {_hm(rec.deadline_at)} 一直没核到({(rec.error or '')[:160]})。"
            f"⛔ 别重发,可能其实已经{done.removeprefix('已')};自己查:{hint}。收据 {rec.request_id}")


def _readback_text(v) -> str:
    """Times in readback evidence as plain family-timezone text (iCloud may store UTC; Alex wants local clock time); unrecognized = _brief as is."""
    d = None
    if isinstance(v, dict) and v.get("dtstart"):
        try:
            d = datetime.fromisoformat(str(v["dtstart"]))
        except ValueError:
            d = None
    if d is None or d.tzinfo is None:
        return _brief(v)
    return f"读回的开始时间 {d.astimezone(home_tz()):%Y-%m-%d %H:%M}({home_tz().key});{_brief(v)}"


def _brief(v) -> str:
    if isinstance(v, dict):
        return ";".join(f"{k}={str(x)[:60]}" for k, x in list(v.items())[:4]) or "—"
    return str(v)[:200] if v is not None else "—"


def notify_owner(cap: Capability, rec: Receipt, outcome: str) -> str:
    """Default notification: via notify.owner_push (Elsa topic → readback class; system bot / no topic → readback.ops), back to the original topic."""
    from .. import notifyclient
    from ..replyto import clean
    msg = compose(cap, rec, outcome)
    if msg is None:
        return "skip"
    origin = clean(rec.origin) if rec.origin else None
    category = "readback" if origin and origin.get("bot") == "elsa" else "readback.ops"
    rid = f"readback-{hashlib.sha256(rec.request_id.encode()).hexdigest()[:20]}-{outcome}"
    return notifyclient.push(msg[0], msg[1], category, rid, reply_to=origin)
