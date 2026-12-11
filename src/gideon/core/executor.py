# -*- coding: utf-8 -*-
"""Unified executor: every capability call goes through here; the rules live in code, not prompts.

Order of one call (don't reorder):
1. The capability exists and is enabled (dev mode may allow disabled; proposed can never run -- it has no implementation);
2. authenticated principal -> actor; the actor may issue commands;
3. params normalized per the registry; missing required -> `needs_clarification` (listing what's missing), ⛔ never guessed;
4. idempotency: write capabilities require a request_id; the same request_id again -> the previous receipt as-is, ⛔ no rerun;
   same id with different params -> rejected;
5. write capabilities take a per-capability mutex;
6. call the handler; write capabilities then call verify to read back -- succeeded only when the read-back confirms;
   a handler raising `BeforeEffectError` (failure before any side effect) -> failed; other exceptions -> unknown (may have taken effect).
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

from ..config import Capability, Registry, resolve_handler
from ..timeutil import home_tz
from . import identity
from .params import normalize, to_jsonable
from .store import FAILED, RUNNING, SUCCEEDED, UNKNOWN, Receipt, Store


class BeforeEffectError(RuntimeError):
    """The handler failed before any side effect (unreachable, precondition unmet) -- safe to record failed."""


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


@dataclass
class Outcome:
    status: str                      # succeeded / failed / unknown / rejected / needs_clarification / running
    capability: str
    message: str = ""
    receipt: Receipt | None = None
    missing: list[str] = field(default_factory=list)
    invalid: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        d = {"status": self.status, "capability": self.capability, "message": self.message}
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
    def __init__(self, registry: Registry, store: Store, *, run=run_cmd, now=None, lock_dir: Path | None = None,
                 allow_disabled: bool = False, host: str | None = None, allow_any_host: bool = False):
        self.reg = registry
        self.store = store
        self.run = run
        self.now = now or (lambda: datetime.now().astimezone())
        self.lock_dir = lock_dir or store.path.parent / "locks"
        self.allow_disabled = allow_disabled
        self.host = host
        self.allow_any_host = allow_any_host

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
                request_id: str | None = None) -> Outcome:
        cap = self.reg.capability(cap_id)
        if cap is None:
            return Outcome("rejected", cap_id, f"no such capability: {cap_id}")
        if cap.status == "proposed":
            return Outcome("rejected", cap_id, f"{cap_id} is only designed (proposed), not implemented")
        if cap.status == "disabled" and not self.allow_disabled:
            return Outcome("rejected", cap_id, f"{cap_id} is implemented but not accepted / enabled (disabled)")
        if cap.runs_on and not self.allow_any_host:
            from ..hostid import HostUnknown, host_id
            try:
                here = self.host or host_id()
            except HostUnknown as e:
                return Outcome("rejected", cap_id, str(e))
            if here not in cap.runs_on:
                return Outcome("rejected", cap_id, f"{cap_id} only runs on {'/'.join(cap.runs_on)}, this is {here}; "
                               f"run it there: ssh <machine> 'cd ~/Personal/Gideon && bin/gideon run {cap_id} …'")
        try:
            actor = identity.actor_for_principal(self.reg, principal_kind, principal_id)
        except identity.IdentityError as e:
            return Outcome("rejected", cap_id, str(e))
        # home time zone: times without a zone are always America/Vancouver (regardless of where the gateway runs or people are)
        now = self.now().astimezone(home_tz())
        params, prob = normalize(cap, raw_params, today=now.date(), tz=home_tz())
        if prob:
            return Outcome("needs_clarification", cap_id, "missing or invalid params", missing=prob.missing, invalid=prob.invalid)
        if cap.kind == "write" and not request_id:
            return Outcome("rejected", cap_id, "write capabilities require a request_id (prevents duplicate execution)")
        rid = request_id or f"r-{uuid.uuid4().hex}"
        jp = to_jsonable(params)
        h = params_hash(cap.id, jp)
        rec, fresh = self.store.begin(request_id=rid, capability=cap.id, kind=cap.kind, params=jp, params_hash=h,
                                      actor=actor.id, principal=f"{principal_kind}:{principal_id}")
        if not fresh:
            if rec.capability != cap.id or params_hash(rec.capability, rec.params) != h:
                # 「已用于另一个请求」 (already used by another request) is a marker matched verbatim by callers (calendar_same / mycity REUSED_MARK)
                return Outcome("rejected", cap_id, f"request_id {rid} 已用于另一个请求 (already used by another request), ⛔ not reused")
            rec.replayed = True
            msg = "same request already executed; returning the previous result (not rerun)" if rec.status != RUNNING else "same request is running"
            return Outcome(rec.status, cap_id, msg, receipt=rec)
        ctx = Context(registry=self.reg, actor=actor.id, principal=f"{principal_kind}:{principal_id}",
                      request_id=rid, run=self.run, now=self.now, store=self.store)
        if cap.kind == "write":
            with self._lock(cap.id):
                return self._run(cap, params, ctx)
        return self._run(cap, params, ctx)

    def _run(self, cap: Capability, params: dict, ctx: Context) -> Outcome:
        try:
            handler = resolve_handler(cap.handler)
        except Exception as e:  # noqa: BLE001 -- failing to load = nothing was done
            rec = self.store.finish(ctx.request_id, FAILED, error=f"handler failed to load: {e}")
            return Outcome(FAILED, cap.id, str(e), receipt=rec)
        try:
            result = handler(params, ctx)
        except BeforeEffectError as e:
            rec = self.store.finish(ctx.request_id, FAILED, error=str(e))
            return Outcome(FAILED, cap.id, str(e), receipt=rec)
        except Exception as e:  # noqa: BLE001
            st = UNKNOWN if cap.kind == "write" else FAILED
            rec = self.store.finish(ctx.request_id, st, error=f"{type(e).__name__}: {e}")
            msg = "error during execution; whether the side effect happened is unconfirmed -- read back first, ⛔ don't rerun" if st == UNKNOWN else f"execution failed: {e}"
            return Outcome(st, cap.id, msg, receipt=rec)
        if cap.kind == "read":
            rec = self.store.finish(ctx.request_id, SUCCEEDED, result=result)
            return Outcome(SUCCEEDED, cap.id, receipt=rec)
        try:
            ok, evidence = resolve_handler(cap.verify)(params, result, ctx)
        except Exception as e:  # noqa: BLE001
            ok, evidence = None, {"error": f"{type(e).__name__}: {e}"}
        st = SUCCEEDED if ok is True else UNKNOWN
        rec = self.store.finish(ctx.request_id, st, result=result, verify=evidence,
                                error="" if ok else "read-back did not confirm the effect")
        return Outcome(st, cap.id, "" if ok else "executed but read-back unconfirmed, ⛔ don't rerun", receipt=rec)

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
        return self.store.recover_stale(cutoff)


def today_local() -> date:
    return datetime.now().astimezone().date()
