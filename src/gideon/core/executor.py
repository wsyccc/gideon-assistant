# -*- coding: utf-8 -*-
"""Unified executor: every capability call goes through here; the rules live in code, not prompts.

Order of one call (don't reorder):
1. The capability exists and is enabled (dev mode may allow disabled; proposed can never run -- it has no implementation);
2. authenticated principal -> actor; the actor may issue commands;
3. params normalized per the registry; missing required -> `needs_clarification` (listing what's missing), ⛔ never guessed;
4. idempotency: write capabilities require a request_id; the same request_id again -> the previous receipt as-is, ⛔ no rerun;
   same id with different params -> rejected;
5. write capabilities take a per-capability mutex;
6. read capabilities: call the handler once; write capabilities: the common write graph (`core/writeflow.py`) --
   prepare -> execute (handler runs once only) -> read back (verify), three outcomes: took effect = succeeded / read and not in effect = failed / the read-back itself errored ->
   back off (1, 5, 10, 15… minutes, up to the capability's read-back window, default 1 hour) and return to the read-back node; meanwhile the receipt is running, held in a PG checkpoint and woken by tick;
   a handler raising `BeforeEffectError` (failure before any side effect) -> failed; other exceptions -> unknown (may have taken effect), ⛔ no rerun.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import subprocess
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from .. import readonly
from ..config import Capability, Registry, resolve_handler
from ..timeutil import home_tz
from . import identity, turnlock
from .params import normalize, to_jsonable
from .store import FAILED, RUNNING, SUCCEEDED, UNKNOWN, Receipt, Store
# the three-way verify contract is exported from here (like BeforeEffectError; the explicit `as` marks an intentional re-export)
from .writeflow import NOT_EFFECTIVE as NOT_EFFECTIVE, ReadbackError as ReadbackError


class BeforeEffectError(RuntimeError):
    """The handler failed before any side effect (unreachable, precondition unmet) -- safe to record failed."""


class RetryableBeforeEffectError(BeforeEffectError):
    """Failed before any side effect, and only temporarily (timeout / cannot connect / handshake timeout / 5xx): certainly not written, redoing the whole thing later may work.
    `kind` is the failure class (`writeretry.KINDS`); the write graph queues a retry only for capabilities registered for that class in `writeretry.TABLE`,
    others are recorded failed like BeforeEffectError. ⛔ Never use it for an unknown outcome (the request may have reached the other side)."""

    def __init__(self, message: str, kind: str):
        super().__init__(message)
        self.kind = kind


#: Sessions started by dispatch (first run + continuations) carry this env var = session id (`notify.owner_push` uses it to tell
#: "on-device verification in a dev session, not production traffic" and defaults to dry-run). The source of truth is here;
#: `dev.relay.DISPATCH_ENV` references it -- don't copy the literal again (two copies drifting apart once caused an incident).
DISPATCH_SESSION_ENV = "GIDEON_DISPATCH_SESSION"


def run_cmd(argv: list[str], *, input: str | None = None, timeout: float = 60) -> tuple[int, str, str]:
    """Default subprocess runner (connectors call it via ctx.run; tests inject fakes)."""
    try:
        p = subprocess.run(argv, input=input, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout}s"
    except OSError as e:
        return 127, "", str(e)


@dataclass
class Context:
    registry: Registry
    actor: str
    principal: str
    request_id: str
    run: Callable[..., tuple[int, str, str]] = run_cmd
    now: Callable[[], datetime] = lambda: datetime.now().astimezone()
    store: Store | None = None   # handlers query receipts for their own dedupe / rate limits instead of keeping separate local state
    # which message this call came from: the Feishu bot passes Alex's thread each turn (`gideon.replyto`); capabilities that start background jobs
    # (deals.search live search) record it so the result returns to that thread; not from a chat (CLI / scheduled) = None. Not part of the params hash (same request across threads)
    origin: dict | None = None


@dataclass
class Outcome:
    status: str                      # succeeded / failed / unknown / rejected / needs_clarification / running
    capability: str
    message: str = ""
    receipt: Receipt | None = None
    missing: list[str] = field(default_factory=list)
    invalid: dict = field(default_factory=dict)
    #: write read-back not yet readable and re-verification scheduled (status still unknown); the readback tick posts the verdict to the original thread
    pending: bool = False

    def as_dict(self) -> dict:
        d = {"status": self.status, "capability": self.capability, "message": self.message}
        if self.pending:
            d["pending"] = True
        if self.missing:
            d["missing"] = self.missing
        if self.invalid:
            d["invalid"] = self.invalid
        if self.receipt:
            d["receipt"] = self.receipt.as_dict()
        return d


def params_hash(cap_id: str, params: dict) -> str:
    blob = json.dumps({"cap": cap_id, "params": params}, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


class Executor:
    #: accepts `execute(..., origin=)`; the wrapper (`gideon.replyto.WithOrigin`) passes origin only to executors with this marker
    accepts_origin = True

    def __init__(self, registry: Registry, store: Store, *, run=run_cmd, now=None, lock_dir: Path | None = None,
                 allow_disabled: bool = False, host: str | None = None, allow_any_host: bool = False,
                 checkpointer: Callable | None = None, can_wait: bool | None = None, notify: Callable | None = None):
        """checkpointer: checkpoint store for the write graph waiting to read back (default NAS PG `flowgraph.pg_checkpointer`; tests inject an in-memory one);
        can_wait: whether this host can "wait and read back later" (default: whether it has the readback tick registered);
        notify: tell Alex when a delayed verdict arrives (default `writeflow.notify_owner`, back to the original thread via notify.owner_push)."""
        from . import writeflow as WF
        self.reg = registry
        self.store = store
        self.run = run
        self.now = now or (lambda: datetime.now().astimezone())
        self.lock_dir = lock_dir or store.path.parent / "locks"
        self.allow_disabled = allow_disabled
        self.host = host
        self.allow_any_host = allow_any_host
        self.checkpointer = checkpointer or WF.pg_checkpointer
        self.can_wait = can_wait
        self.notify = notify or WF.notify_owner

    @contextmanager
    def _lock(self, key: str):
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        with (self.lock_dir / f"{key}.lock").open("w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def execute(self, cap_id: str, raw_params: dict, *, principal_kind: str, principal_id: str,
                request_id: str | None = None, origin: dict | None = None) -> Outcome:
        cap = self.reg.capability(cap_id)
        if cap is None:
            return Outcome("rejected", cap_id, f"no such capability: {cap_id}")
        if cap.status == "proposed":
            return Outcome("rejected", cap_id, f"{cap_id} is only designed (proposed), not implemented")
        if cap.status == "disabled" and not self.allow_disabled:
            return Outcome("rejected", cap_id, f"{cap_id} is implemented but not accepted / enabled (disabled)")
        from .. import site
        try:
            here_anyway = site.runs_here(cap.handler)           # own installation with a direct Home Assistant address (site.toml)
        except site.SiteError as e:
            return Outcome("rejected", cap_id, str(e))
        if cap.runs_on and not self.allow_any_host and not here_anyway:
            from ..hostid import HostUnknown, host_id
            try:
                here = self.host or host_id()
            except HostUnknown as e:
                return Outcome("rejected", cap_id, str(e))
            if here not in cap.runs_on:
                return Outcome("rejected", cap_id, f"{cap_id} only runs on {'/'.join(cap.runs_on)}, this is {here}; "
                               f"run it there: ssh <machine> 'cd ~/Personal/Gideon && bin/gideon run {cap_id} …'")
        try:
            actor = identity.actor_for_principal(self.reg, principal_kind, principal_id, readonly_ok=True)
        except identity.IdentityError as e:
            return Outcome("rejected", cap_id, str(e))
        if deny := readonly.denial(self.reg, actor, cap):      # read-only family member tier: anything off the allowlist / any write is refused
            return Outcome("rejected", cap_id, deny)
        # home time zone: times without a zone are always America/Vancouver (regardless of where the gateway runs or people are)
        now = self.now().astimezone(home_tz())
        params, prob = normalize(cap, raw_params, today=now.date(), tz=home_tz())
        if prob:
            return Outcome("needs_clarification", cap_id, "missing or invalid params", missing=prob.missing, invalid=prob.invalid)
        if cap.kind == "write" and not request_id:
            return Outcome("rejected", cap_id, "write capabilities require a request_id (prevents duplicate execution)")
        if cap.kind == "write" and turnlock.dead():       # a turn abandoned on timeout in the message queue woke up
            return Outcome("rejected", cap_id, "this turn timed out and was abandoned; not executed")
        rid = request_id or f"r-{uuid.uuid4().hex}"
        jp = to_jsonable(params)
        h = params_hash(cap.id, jp)
        rec, fresh = self.store.begin(request_id=rid, capability=cap.id, kind=cap.kind, params=jp, params_hash=h,
                                      actor=actor.id, principal=f"{principal_kind}:{principal_id}")
        if not fresh:
            if rec.capability != cap.id or params_hash(rec.capability, rec.params) != h:
                # 「已用于另一个请求」 (already used by another request) is a marker matched verbatim by callers (calendar_same / mycity REUSED_MARK)
                return Outcome("rejected", cap_id, f"request_id {rid} 已用于另一个请求 (already used by another request), ⛔ not reused")
            if not actor.can_invoke:      # the read-only tier gets no replay: old receipts were filtered for that person / permission
                return Outcome("rejected", cap_id, readonly.DENY_MESSAGE)
            rec.replayed = True
            if rec.status == RUNNING and rec.phase in ("handover", "wait", "rhandover", "retry"):    # waiting for a later read-back / pre-write retry: same answer as the first time (unknown + pending)
                from .writeflow import pending_message, retry_message
                msg = retry_message(rec) if rec.phase in ("rhandover", "retry") else pending_message(rec)
                return Outcome(UNKNOWN, cap_id, "same request already executed (not rerun). " + msg, receipt=rec, pending=True)
            msg = "same request already executed; returning the previous result (not rerun)" if rec.status != RUNNING else "same request is running"
            return Outcome(rec.status, cap_id, msg, receipt=rec)
        ctx = Context(registry=self.reg, actor=actor.id, principal=f"{principal_kind}:{principal_id}",
                      request_id=rid, run=self.run, now=self.now, store=self.store,
                      origin=dict(origin) if isinstance(origin, dict) and origin else None)
        if cap.kind == "write":
            with turnlock.pinned(), self._lock(cap.id):   # don't yield the handling lock while holding the capability lock (two threads would deadlock)
                return self._run(cap, params, ctx)
        return self._run(cap, params, ctx)

    def _run(self, cap: Capability, params: dict, ctx: Context) -> Outcome:
        if cap.kind == "write":
            from .writeflow import run_write
            st, msg, pending = run_write(self, cap, params, ctx)
            return Outcome(st, cap.id, msg, receipt=self.store.get(ctx.request_id), pending=pending)
        try:
            handler = resolve_handler(cap.handler)
        except Exception as e:  # broad catch is intentional -- failing to load = nothing was done
            rec = self.store.finish(ctx.request_id, FAILED, error=f"handler failed to load: {e}")
            return Outcome(FAILED, cap.id, str(e), receipt=rec)
        try:
            result = handler(params, ctx)
        except BeforeEffectError as e:
            rec = self.store.finish(ctx.request_id, FAILED, error=str(e))
            return Outcome(FAILED, cap.id, str(e), receipt=rec)
        except Exception as e:  # broad catch is intentional -- read capability error = failed (writes don't come here)
            rec = self.store.finish(ctx.request_id, FAILED, error=f"{type(e).__name__}: {e}")
            return Outcome(FAILED, cap.id, f"execution failed: {e}", receipt=rec)
        rec = self.store.finish(ctx.request_id, SUCCEEDED, result=result)
        return Outcome(SUCCEEDED, cap.id, receipt=rec)

    def prepare(self, cap_id: str, raw_params: dict) -> tuple[dict | None, Outcome | None]:
        """Pre-check before holding a write: -> (normalized JSON-able params, None) or (None, needs_clarification).
        Relative dates (明天, tomorrow) are fixed to absolute dates now and stored with the pending confirmation, so confirming after midnight doesn't drift."""
        cap = self.reg.capability(cap_id)
        if cap is None:
            return None, Outcome("rejected", cap_id, f"no such capability: {cap_id}")
        now = self.now().astimezone(home_tz())
        params, prob = normalize(cap, raw_params, today=now.date(), tz=home_tz())
        if prob:
            return None, Outcome("needs_clarification", cap_id, "missing or invalid params", missing=prob.missing, invalid=prob.invalid)
        return to_jsonable(params), None

    def normalized_hash(self, cap_id: str, raw_params: dict) -> str | None:
        """Hash of normalized params (the gateway derives request_ids from it: 「明天」 and "2026-10-18" are the same thing). Invalid params -> None."""
        cap = self.reg.capability(cap_id)
        if cap is None:
            return None
        now = self.now().astimezone(home_tz())
        params, prob = normalize(cap, raw_params, today=now.date(), tz=home_tz())
        return None if prob else params_hash(cap.id, to_jsonable(params))

    def recover(self, older_than: timedelta = timedelta(minutes=30)) -> int:
        cutoff = (datetime.now(timezone.utc) - older_than).isoformat(timespec="seconds")
        from .writeflow import _cannot_wait
        return self.store.recover_stale(cutoff, now=self.now().astimezone(timezone.utc), tick=_cannot_wait(self) is None)


def today_local() -> date:
    return datetime.now().astimezone().date()
