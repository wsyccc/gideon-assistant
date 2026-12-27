# -*- coding: utf-8 -*-
"""Client for the "ticket lifecycle" of the account pool (pool repo `docs/design/ticketflow.md`): `flow_start` gets an account → run → on rate limit `flow_report`
(the pool cools that account, switches avoiding it, returns a new ticket) → wrap up with `flow_report ok / failed`.

⛔ Gideon never sleeps until the limit lifts, never tracks cooldowns, never rotates accounts itself: on a rate limit it only reports the outcome, and the pool answers with a
**new ticket** (switched: continue at once), **wait** (whole chain out of accounts: earliest recovery time given by the pool, ask again then), or **undefined / exhausted** (needs a human).
The pool-side state machine (LangGraph + sqlite checkpoints) lives on the pool host; this module only maps thinly + fetches env + reaps local orphan tickets (the opening process died and nobody closed).

- Replies parse into `Step` (`kind` ∈ ticket / wait / undefined / exhausted / closed / duplicate / error), ⛔ credentials never in `Step.__repr__` / logs:
  `env` only in `Step.env` (repr off), obtained via `load_env` (pool host reads the whole `env_file`; other machines read `remote.env` + local files named by `env_from_files`).
- Pool unreachable / auth / tool errors: `poolclient` exceptions propagate to the caller (`SessionAuth` folds them into "no account for now", ⛔ no fallback to old local code).
- Orphan tickets: each opened ticket is recorded in `<state dir>/agents/pool-flow-open.json` (owner pid / boot id / session id); if the opener died and no model subprocess still holds
  the shared lock (`run_with_ticket`) → `reap_orphans` closes it at the pool as failed (pool TTL is the last backstop).
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from . import poolclient as PC
from . import ticketproc as TP
from .base import agents_dir, write_private

LOG = logging.getLogger(__name__)

TICKET, WAIT, UNDEFINED, EXHAUSTED, CLOSED, DUPLICATE, ERROR = (
    "ticket", "wait", "undefined", "exhausted", "closed", "duplicate", "error")
#: outcome words of `flow_report` (known to the pool's `ticketflow`): limited / auth_failed = switch account; transient = pick the same slot again; ok / failed = wrap up; retry / abandon = used while waiting to retry
OUTCOMES = frozenset({"ok", "limited", "auth_failed", "transient", "failed", "retry", "abandon"})
OPEN_FILE = "pool-flow-open.json"
#: flows left to reap after a request timeout: reaped only this long after recording (the opener is probably still in its own `recover`)
LOST_GRACE_S = 60.0
#: how long a to-reap row that can't be verified (unreadable pool reply) is kept, then dropped (pool TTL backstop)
LOST_MAX_AGE_S = 86400.0


@dataclass(frozen=True)
class Step:
    """One step returned by the pool. Only `kind == ticket` has `ticket` / `account` / `env`."""
    kind: str
    flow: str = ""
    ticket: str = ""
    account: str = ""            # account name (claude)
    account_id: str = ""         # account id (claude:claude / claude-api:claude)
    family: str = ""
    tier: str = ""               # subscription / paid / agy …
    model: str = ""
    effort: str = ""
    until: float | None = None   # wait: earliest recovery time from the pool (None = pool can't tell either)
    reasons: dict = field(default_factory=dict)
    note: str = ""
    why: str = ""                # explanation for error / unavailable
    usable: bool = True          # can this ticket be used on this machine (other machines can't get the key slot / agy shell = False)
    promoted: bool = False       # soon-expiring gifted credit promoted by the pool (agy key slot: not "pay as you go")
    carry: dict = field(default_factory=dict, repr=False)
    env: dict = field(default_factory=dict, repr=False)

    @property
    def is_ticket(self) -> bool:
        return self.kind == TICKET


# ---------------------------------------------------------------- env (⛔ values are credentials: never printed or logged)

def _parse_env_text(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        if "=" not in line or line.lstrip().startswith("#"):
            continue
        k, _, v = line.partition("=")
        out[k.strip()] = v
    return out


def _expand(p: str) -> str:
    return os.path.expanduser(p)


def load_env(out: Mapping[str, Any]) -> tuple[dict[str, str], str]:
    """Envelope → (env to add to the subprocess, why unusable). Empty value = unset this key (env-file convention); ⛔ the return value holds credentials.
    The pool host (`remote.pool_host`) reads the whole `env_file`; other machines read `remote.env` (`~/` expanded locally) + `remote.env_from_files` (key ← local file content)."""
    remote = out.get("remote") if isinstance(out.get("remote"), dict) else {}
    env_file = str(out.get("env_file") or remote.get("env_file") or "")
    if remote.get("pool_host") or (not remote and env_file):
        try:
            return _parse_env_text(Path(env_file).read_text(encoding="utf-8")), ""
        except OSError as e:
            return {}, f"cannot read the env file delivered by the pool ({type(e).__name__}): wrong machine or file expired"
    if not remote.get("usable_remotely"):
        return {}, str(remote.get("why") or "the pool says this slot is unusable on this machine")[:200]
    env = {str(k): (_expand(str(v)) if str(v).startswith("~") else str(v)) for k, v in (remote.get("env") or {}).items()}
    for k, rel in (remote.get("env_from_files") or {}).items():
        try:
            env[str(k)] = Path(_expand(str(rel))).read_text(encoding="utf-8").strip()
        except OSError as e:
            return {}, f"cannot read credential file {k} sent by the pool ({type(e).__name__}): fleet-push has not reached this machine yet"
    return env, ""


# ---------------------------------------------------------------- reply → Step

def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def parse(out: Mapping[str, Any], *, with_env: bool = True) -> Step:
    """Envelope of `flow_start` / `flow_report` → Step. Unrecognised → kind=error (⛔ never treated as having an account)."""
    res = out.get("result") if isinstance(out.get("result"), dict) else {}
    flow = str(res.get("flow") or "")
    status = str(res.get("status") or "")
    note = str(res.get("note") or "")[:300]
    rc = out.get("rc")
    inner = res.get("result") if isinstance(res.get("result"), dict) else {}
    if "duplicate" in (status, note.lower()) or res.get("duplicate"):
        return Step(DUPLICATE, flow=flow, note=note)
    if res.get("kind") == "ticket" and res.get("id"):
        ch = res.get("choice") if isinstance(res.get("choice"), dict) else {}
        env, why = load_env(out) if with_env else ({}, "")
        return Step(TICKET, flow=flow, ticket=str(res["id"]), account=str(ch.get("name") or ""),
                    account_id=str(ch.get("account") or ""), family=str(res.get("family") or ""),
                    tier=str(res.get("tier") or ch.get("tier") or ""), model=str(res.get("model") or ch.get("model") or ""),
                    effort=str(res.get("effort") or ""), note=note, why=why, usable=not why, promoted=bool(ch.get("promoted")),
                    carry=dict(res.get("carry") or {}), env=env)
    if status in ("done", "failed", "abandoned"):         # wrapped up: an abandon reply still carries the last "wait", so check status first (recorded from real replies)
        return Step(CLOSED, flow=flow, note=status)
    kind = str(inner.get("kind") or "")
    if kind == "wait" or (rc == 75 and not inner.get("kind")):
        reasons = {str(k): str(v) for k, v in (inner.get("reasons") or {}).items()}
        return Step(WAIT, flow=flow, until=_num(inner.get("until")), reasons=reasons, note=note)
    if kind == "undefined" or rc == 78:
        return Step(UNDEFINED, flow=flow, note=note, why=str(inner.get("why") or inner.get("reason") or "no model order defined")[:200])
    if status == "exhausted":
        return Step(EXHAUSTED, flow=flow, note=note, why="the pool says account switches for this item are used up (bouncing between two accounts)")
    return Step(ERROR, flow=flow, note=note, why=f"unrecognised pool reply (rc={rc} status={status or 'none'})")


# ---------------------------------------------------------------- one flow

class Flow:
    """Caller handle for one ticket's lifecycle: at most one ticket in hand; `start` gets an account, `report` reports the outcome (rate limit switches automatically).

    The flow id is chosen on this side (the pool accepts a `flow` argument): if the request times out / the response is lost the pool may already have opened a ticket, and knowing the flow id lets `flow_show` recover it (`recover`);
    if it can't be recovered (pool still unreachable) the flow is recorded for reaping (`record_lost`) and `reap_orphans` collects it later, ⛔ so an unclaimed ticket doesn't hold quota until the pool TTL."""

    def __init__(self, *, machine: str = "", start_fn: Callable[..., dict] | None = None,
                 report_fn: Callable[..., dict] | None = None, show_fn: Callable[..., dict] | None = None):
        self.machine = machine or machine_key()
        self._start, self._report = start_fn or PC.flow_start, report_fn or PC.flow_report
        self._show = show_fn or PC.flow_show
        self.flow = ""
        self.ticket = ""
        #: after the latest `report` timed out, the "account fault re-report" was handed to the to-reap row (`reap_orphans` re-sends only after verifying past the grace period): the caller must not report_outcome right away
        self.outcome_deferred = False

    def start(self, *, site: str, category: str, task_id: str = "", orders: Mapping[str, Any] | None = None,
              size: str = "", avoid: tuple[str, ...] = (), **kw: Any) -> Step:
        fid = f"gideon-{uuid.uuid4().hex[:12]}"
        args: dict[str, Any] = {"site": site, "category": category, "size": size or None, "task_id": task_id or None,
                                "orders": dict(orders) if orders else None, "machine": self.machine or None,
                                "avoid": list(avoid) or None, "flow": fid}
        try:
            step = parse(self._start(args, **kw))
        except PC.PoolUnreachable:
            self.flow, self.ticket = fid, ""
            step = self._recover_or_record_lost(fid, "")
            if step is None:
                raise
        self._adopt(step)
        return step

    def report(self, outcome: str, *, until: float | None = None, usage: Mapping[str, Any] | None = None,
               cost_usd: float | None = None, evidence: Mapping[str, Any] | None = None, **kw: Any) -> Step:
        """`evidence` = args of the ticketless `report_outcome` to send if this report didn't land: after a timeout the pool answered (`flow_show` missing / old ticket / unreadable) without showing
        whether this report took effect, so the re-send goes to the to-reap row (`reap_orphans` checks again after the grace period and re-sends only if the pool didn't use it), and `outcome_deferred` is set."""
        if outcome not in OUTCOMES:
            raise ValueError(f"unknown outcome word {outcome!r}")
        self.outcome_deferred = False
        args: dict[str, Any] = {"flow": self.flow, "ticket": self.ticket or None, "outcome": outcome,
                                "until": until, "usage": dict(usage) if usage else None, "cost_usd": cost_usd}
        old_ticket = self.ticket
        try:
            step = parse(self._report(args, **kw))
        except PC.PoolUnreachable:
            step = self._recover_or_record_lost(self.flow, old_ticket, evidence)
            if step is None:
                raise
        if step.kind == DUPLICATE:                         # the pool already received this report: local state is behind, fetch what the pool holds
            recovered = self.recover()
            if recovered.kind != ERROR:
                step = recovered
        self._adopt(step)
        return step

    def recover(self) -> Step:
        """`flow_show`: after a lost response, fetch the pool's current state of this flow (ticket + env). Pool unreachable / errors propagate."""
        return parse(self._show(self.flow))

    def _recover_or_record_lost(self, flow: str, old_ticket: str, evidence: Mapping[str, Any] | None = None) -> Step | None:
        """Request timed out / no answer: the pool may have processed it. `flow_show` shows a changed state (new ticket / wrapped up) → return it; otherwise return None (caller handles as "unreachable")
        and **always record for reaping** (`record_lost`): "no such flow" / still the old ticket / unreadable don't prove the request never arrived (it may still be queued in the pool and open a ticket later),
        `reap_orphans` checks again after the grace period. Ticketless re-report (`evidence`): pool answered but undecidable = hand it to the to-reap row (the pool may have used this report, sending now would report twice,
        send only after verifying); pool didn't answer (`flow_show` unreachable too) = caller sends it right away (goes to the retry queue): better to lengthen a cooldown than let a rate-limited account be picked again."""
        try:
            step = parse(self._show(flow))
        except PC.PoolUnreachable:
            record_lost(flow, old_ticket=old_ticket)
            return None
        except (PC.PoolError, TypeError, AttributeError, ValueError):     # pool answers "none" / malformed reply: undecidable, record anyway
            step = None
        if step is not None and not (step.is_ticket and step.ticket == old_ticket) and step.kind != ERROR:
            return step
        record_lost(flow, old_ticket=old_ticket, evidence=evidence)
        self.outcome_deferred = bool(evidence)
        return None

    def _adopt(self, step: Step) -> None:
        self.flow = step.flow or self.flow
        self.ticket = step.ticket if step.is_ticket else ""

    def reset(self) -> None:
        self.flow, self.ticket = "", ""
        self.outcome_deferred = False


def machine_key() -> str:
    """This machine's name in the account table `fleet.machines` (friday / server / mac / rusty = Gideon machine ids); unrecognised → empty (the pool treats it as "another machine")."""
    try:
        from ..hostid import host_id
        return host_id()
    except (OSError, ValueError, RuntimeError, ImportError, LookupError):
        return ""


# ---------------------------------------------------------------- local orphan-ticket reaping

def open_path() -> Path:
    return agents_dir() / OPEN_FILE


def _load(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _update(fn: Callable[[dict], None], path: Path | None = None) -> None:
    p = path or open_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(p) + ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        d = _load(p)
        fn(d)
        write_private(p, json.dumps(d, ensure_ascii=False, indent=1))
    finally:
        os.close(fd)


def record_open(step: Step, *, session_id: str = "", path: Path | None = None) -> None:
    """Record the owner (process pid / boot id / session id) as soon as a ticket is opened, ⛔ no credentials."""
    owner = TP.ticket_owner(session_id)
    row = {"flow": step.flow, "ticket": step.ticket, "account": step.account_id or step.account, "owner": owner, "at": time.time()}
    _update(lambda d: d.__setitem__(step.ticket, row), path)


def record_lost(flow: str, *, old_ticket: str = "", evidence: Mapping[str, Any] | None = None, path: Path | None = None) -> None:
    """Request timeout: record for reaping (`reap_orphans` re-checks with `flow_show` once the pool is reachable after the grace period: close a new ticket as failed, abandon if none).
    `old_ticket` = the ticket held before the report (still that one = this report didn't land, ⛔ don't close it again, the caller's pending settlement does);
    `evidence` = `report_outcome` args to re-send if this report didn't land (sent only when the pool didn't use it, ⛔ never a second cooldown on top of one already applied)."""
    row: dict[str, Any] = {"flow": flow, "ticket": "", "lost": True, "owner": TP.ticket_owner(""), "at": time.time()}
    if old_ticket:
        row["old_ticket"] = old_ticket
    if evidence:
        row["evidence"] = dict(evidence)
    _update(lambda d: d.__setitem__(f"lost:{flow}", row), path)


def forget_key(key: str, *, path: Path | None = None) -> None:
    _update(lambda d: d.pop(key, None), path)


def forget(ticket: str, *, path: Path | None = None) -> None:
    if ticket:
        _update(lambda d: d.pop(ticket, None), path)
        try:
            TP.worker_state(TP.worker_path(ticket, str(path or open_path())), remove=True)
        except (OSError, ValueError):
            pass


def bind_session(ticket: str, session_id: str, *, path: Path | None = None) -> None:
    def bind(d: dict) -> None:
        if isinstance(d.get(ticket), dict) and isinstance(d[ticket].get("owner"), dict):
            d[ticket]["owner"]["session_id"] = session_id
    _update(bind, path)


def run_with_ticket(ticket: str, run: Callable, argv: list[str], **kwargs: Any):
    """The model subprocess inherits this ticket's shared file lock: if the opener is killed while the child still runs, the reaper sees it is "still in use" (`ticketproc.run_with_ticket`)."""
    return TP.run_with_ticket(ticket, run, argv, path=str(open_path()), **kwargs)


def reap_orphans(*, report_fn: Callable[..., dict] | None = None, dry_run: bool = False, path: Path | None = None,
                 **kw: Any) -> dict:
    """Opener dead and no subprocess holding the lock → close at the pool as failed (no subprocess ever started = zero cost). Pool unreachable: keep for next time."""
    p = path or open_path()
    rep = report_fn or PC.flow_report
    out: dict = {"checked": 0, "reaped": [], "kept": 0, "errors": [], "dry_run": dry_run}
    p.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(str(p) + ".reap.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            out["busy"] = True                # another process is already reaping (runs on every pick): don't report the same orphan twice
            return out
        return _reap(p, rep, out, dry_run, kw)
    finally:
        os.close(lock_fd)


def _reap(p: Path, rep: Callable[..., dict], out: dict, dry_run: bool, kw: dict) -> dict:
    rows = _load(p)
    out["checked"] = len(rows)
    for key, row in rows.items():
        owner = row.get("owner") if isinstance(row, dict) else None
        if not isinstance(owner, dict):
            continue
        lost = bool(row.get("lost"))
        if lost:
            if time.time() - float(row.get("at") or 0) < LOST_GRACE_S:
                continue                   # just recorded: the opener is probably still recovering
        elif TP.process_alive(owner) is not False:
            continue
        else:
            try:
                attempted, running = TP.worker_state(TP.worker_path(key, str(p)))
            except ValueError:
                continue
            if running:
                continue
        if not dry_run:
            try:
                _close_row(key, row, lost, owner, attempted if not lost else False, rep, kw)
            except _Unverified:
                continue                   # this row can't be verified: keep for next time, ⛔ don't block the rest
            except (PC.PoolUnreachable, PC.PoolAuthError) as e:
                out["errors"].append({"ticket": key, "error": type(e).__name__})
                break                  # pool unreachable / wrong key: don't wait a timeout per ticket, leave for next time
            except PC.PoolError as e:      # pool explicitly says the ticket / flow is absent or closed (common past TTL): log, drop the row, ⛔ don't block the rest
                out.setdefault("dropped", []).append({"ticket": key, "error": str(e)[:120]})
            forget_key(key, path=p)
            if not lost:
                try:
                    TP.worker_state(TP.worker_path(key, str(p)), remove=True)
                except (OSError, ValueError):
                    pass
            LOG.info("released orphan pool ticket %s (%s), opener pid %s", key, row.get("account"), owner.get("pid"))
        out["reaped"].append({"ticket": key, "account": row.get("account"), "pid": owner.get("pid"),
                              "session_id": owner.get("session_id", "")})
    out["kept"] = len(rows) - len(out["reaped"])
    return out


def _close_row(key: str, row: dict, lost: bool, owner: dict, attempted: bool, rep: Callable[..., dict], kw: dict) -> None:
    if lost:                               # flows left by request timeouts: if the pool holds a ticket, close it as unused; abandon flows waiting to retry
        flow, evidence = str(row.get("flow") or ""), row.get("evidence")
        try:
            step = _parse_or_error(PC.flow_show(flow))
        except PC.PoolToolError:           # pool says no such flow = the request never arrived: this report didn't land
            _resend_outcome(evidence)
            raise
        old = str(row.get("old_ticket") or "")
        if step.kind == ERROR:             # unreadable: not verified, check next time (dropped only if still unreadable after LOST_MAX_AGE_S, re-report sent once)
            if time.time() - float(row.get("at") or 0) < LOST_MAX_AGE_S:
                raise _Unverified("flow_show reply unreadable, verify next time")
            _resend_outcome(evidence)
        elif step.is_ticket and old and step.ticket == old:
            _resend_outcome(evidence)      # still the pre-report ticket: this report didn't land (the old ticket is closed by the caller's pending settlement)
        elif step.is_ticket:
            rep({"flow": flow, "ticket": step.ticket, "outcome": "failed", "cost_usd": 0}, **kw)
        elif step.kind == WAIT:
            rep({"flow": flow, "outcome": "abandon"}, **kw)
        elif step.kind == CLOSED:
            _resend_outcome(evidence)      # pool holds no ticket and isn't waiting: the caller already closed the old one as failed = report didn't land (otherwise there would be a new ticket / wait)
        return
    args: dict[str, Any] = {"flow": row.get("flow"), "ticket": key, "outcome": "failed"}
    if owner.get("worker_guard") is True and not attempted:
        args["cost_usd"] = 0
    rep(args, **kw)


def _resend_outcome(evidence: Any) -> None:
    """The timed-out report wasn't used by the pool: re-send a ticketless `report_outcome` (if unreachable it goes to the retry queue, not lost)."""
    if isinstance(evidence, dict) and evidence:
        try:
            PC.send_or_spool("report_outcome", evidence)
        except PC.PoolToolError as e:        # pool explicitly rejected this re-report: log and drop; unreachable already queued, wrong key propagates (the row stays)
            LOG.warning("re-report to pool \"%s %s\" rejected: %s", evidence.get("account"), evidence.get("outcome"), type(e).__name__)


class _Unverified(Exception):
    """This row can't be verified this round (unreadable pool reply): check again next time without stopping the whole round."""


def _parse_or_error(out: Mapping[str, Any]) -> Step:
    try:
        return parse(out, with_env=False)
    except (TypeError, AttributeError, ValueError):       # malformed reply (bad carry / reasons shape): treat as unreadable
        return Step(ERROR, why="malformed pool reply")
