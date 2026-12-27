# -*- coding: utf-8 -*-
"""codex account picking / outcome reporting via the account pool: `pick_family family=codex` picks → `Pick` (name + child env),
after the run `report_outcome` reports ok / limited / auth_failed.

Credential files are **delivered only by the pool** (friday's fleet-push ships `CODEX_HOME/auth.json` to each machine, without refresh_token; refresh only on friday):
Gideon ⛔ reads tokens from the NAS database, ⛔ generates / caches auth.json; it takes the pool's `CODEX_HOME` and **symlinks** its `auth.json` into its own throwaway
`CODEX_HOME` (`link_auth`; config.toml is Gideon's own read-only sandbox profile), deleting dir and link afterwards. The paid slot's (API key) key is in the pool's env,
passed via child env, ⛔ written to disk, ⛔ printed.

Pool unreachable / auth / tool error: `pick` returns `kind=error` (⛔ fall back to local picking, ⛔ assume an account); callers turn it into "no account for now".
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from . import poolclient as PC
from . import poolflow as PF

CHOICE, WAIT, ERROR = "choice", "wait", "error"
TIER_PAID = "paid"
#: if codex tries to refresh, the request goes here (local discard port, nobody listening): the delivered auth.json has no refresh token; refresh only on friday
DEAD_REFRESH_URL = "http://127.0.0.1:9/gideon-never-refresh"
CALLER_PREFIX = "gideon/"


@dataclass(frozen=True)
class Pick:
    """One step of the pool's `pick_family`. `account` / `env` only when `kind == choice`; ⛔ `env` holds credentials (paid slot), repr off."""
    kind: str
    account: str = ""            # account id (codex:codex), for reporting / avoid
    name: str = ""               # account name (codex)
    tier: str = ""               # subscription / paid
    key_sha: str = ""            # fingerprint of the paid key (from the pool, not the key)
    until: float | None = None   # wait: earliest usable time
    reasons: dict = field(default_factory=dict)
    why: str = ""                # explanation for error / slot unusable on this machine
    usable: bool = True
    env: dict = field(default_factory=dict, repr=False)

    @property
    def is_choice(self) -> bool:
        return self.kind == CHOICE

    @property
    def paid(self) -> bool:
        return self.tier == TIER_PAID

    @property
    def pool_home(self) -> str:
        """The pool's CODEX_HOME (where it delivers auth.json); paid slots may have none."""
        return str(self.env.get("CODEX_HOME") or "")


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def parse(out: Mapping[str, Any]) -> Pick:
    """`pick_family` envelope → Pick. Unrecognized → kind=error (⛔ assume an account)."""
    res = out.get("result") if isinstance(out.get("result"), dict) else {}
    rc = out.get("rc")
    kind = str(res.get("kind") or "")
    if kind == "wait" or rc == 75:
        raw = res.get("reasons")
        reasons = {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
        return Pick(WAIT, until=_num(res.get("until")), reasons=reasons)
    if kind == "choice" and res.get("account"):
        env, why = PF.load_env(out)
        return Pick(CHOICE, account=str(res["account"]), name=str(res.get("name") or ""), tier=str(res.get("tier") or ""),
                    key_sha=str(res.get("key_sha") or ""), why=why, usable=not why, env=env)
    return Pick(ERROR, why=f"unrecognized account pool reply (rc={rc} kind={kind or 'none'})")


def pick(caller: str, *, allow_paid: bool = True, avoid: list[str] | tuple[str, ...] = (), machine: str | None = None,
         call_fn=None) -> Pick:
    """Ask the pool for a codex account. Unreachable / auth / tool error → `Pick(kind=error)` (⛔ local fallback).
    `allow_paid=False` also sends `no_keys` (no API key slots); `avoid` = account ids already tried for this order."""
    fn = call_fn or PC.pick_family
    args = {"family": "codex", "caller": caller, "allow_paid": bool(allow_paid), "no_keys": not allow_paid,
            "avoid": list(avoid) or None, "machine": (machine if machine is not None else PF.machine_key()) or None}
    try:
        return parse(fn(args))
    except PC.PoolError as e:
        return Pick(ERROR, why=f"account pool did not answer: {type(e).__name__}")


def report(account: str, outcome: str, *, reason: str = "", until: float | None = None, key_sha: str = "",
           call_fn=None) -> bool:
    """Report the outcome to the pool (`report_outcome`; limited carries `until` = recovery time the caller read). Unsendable → pending queue; returns whether the pool got it."""
    from .creds import scrub
    fn = call_fn or PC.report_outcome
    text = scrub(reason)[-2000:] if reason else None         # the reason contains codex output / stderr tail: redact before it leaves (pool + local queue)
    args = {"family": "codex", "account": account, "outcome": outcome, "output_text": text,
            "key_sha": key_sha or None, "until": until if outcome == "limited" else None}
    try:
        return bool(fn(args).get("sent", True))
    except (PC.PoolError, OSError):
        return False


def auth_source(pick_: Pick) -> Path | None:
    """Path of the delivered auth.json for a subscription slot (paid slot / no dir → None)."""
    if pick_.paid or not pick_.is_choice or not pick_.pool_home:
        return None
    return Path(pick_.pool_home).expanduser() / "auth.json"


def ready(pick_: Pick) -> str:
    """Whether this slot is usable on this machine now: empty = yes; else a one-line reason (env unreadable / delivered auth.json not here yet).
    Callers put unusable accounts in avoid and pick the next, ⛔ reporting it to the pool as an account problem (it's local delivery, not a bad account)."""
    if not pick_.usable:
        return pick_.why or "the pool's slot is unusable on this machine"
    if not pick_.paid and pick_.is_choice:
        src = auth_source(pick_)
        if src is None or not src.is_file():
            return f"no auth.json in the pool's CODEX_HOME ({pick_.pool_home or 'empty'}): fleet-push hasn't delivered it to this machine yet"
    return ""


def source_stamp(pick_: Pick) -> tuple[int, int] | None:
    """(mtime_ns, size) of the pool's auth.json: compared after the run; changed = rewritten meanwhile / replaced by the pool (notice only, ⛔ touch it)."""
    src = auth_source(pick_)
    try:
        st = src.stat() if src is not None else None
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size) if st is not None else None


def link_auth(pick_: Pick, home: Path) -> str:
    """Subscription slot: symlink the delivered `auth.json` into the throwaway / session `CODEX_HOME` (⛔ copy contents). Empty = ok, else a one-line reason.
    Paid slot / no pool dir → nothing (paid uses the key in env). Never raises OSError."""
    if pick_.paid or not pick_.is_choice:
        return ""
    why = ready(pick_)
    if why:
        return why
    dest = Path(home) / "auth.json"
    try:
        dest.unlink(missing_ok=True)
        os.symlink(auth_source(pick_), dest)
    except OSError as e:
        return f"symlinking the pool's auth.json failed ({type(e).__name__})"
    return ""


def unlink_auth(home: Path) -> None:
    """Remove the `auth.json` symlink (or a leftover real file) in the session `CODEX_HOME`."""
    Path(home, "auth.json").unlink(missing_ok=True)


def session_env(pick_: Pick, home: Path) -> dict[str, str]:
    """For sessions (dispatch / relay): keys to overlay on the child env, **empty value = strip the key** (`relay.apply_env` convention, same as agy login slot):
    paid slot brings the pool's non-empty keys (`CODEX_API_KEY`), subscription slot sets the dead refresh URL and strips inherited `CODEX_API_KEY` / `OPENAI_API_KEY`."""
    env = {k: (str(v) if v else "") for k, v in pick_.env.items() if k != "CODEX_HOME"}
    env["CODEX_HOME"] = str(home)
    if not pick_.paid:
        env["CODEX_REFRESH_TOKEN_URL_OVERRIDE"] = DEAD_REFRESH_URL
    return env


def child_env(pick_: Pick, home: Path, base: dict[str, str]) -> dict[str, str]:
    """Child env = clean base + pool keys (empty = strip) + our throwaway `CODEX_HOME`; subscription slot also gets the dead refresh URL. ⛔ Return value holds credentials (paid slot)."""
    env = dict(base)
    for k, v in pick_.env.items():
        if v:
            env[k] = str(v)
        else:
            env.pop(k, None)
    env["CODEX_HOME"] = str(home)
    if not pick_.paid:
        env["CODEX_REFRESH_TOKEN_URL_OVERRIDE"] = DEAD_REFRESH_URL
    return env
